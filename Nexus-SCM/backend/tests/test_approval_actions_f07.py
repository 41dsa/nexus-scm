"""F07 审批与外部动作内核测试。

覆盖：审批路由匹配与冲突阻断、授权冻结快照、自批与顺序/摘要/过期拒绝、
审批通过生成动作发件箱、执行前复验、外部回执状态归一、原单查证、
仓储实物流、收货与质量放行累计上限、冲正与财务凭证补交。
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tests.test_identity_audit import Seeded, call, expected_problem


@dataclass
class World:
    seeded: Seeded
    origin_id: uuid.UUID
    dest_id: uuid.UUID
    material_id: uuid.UUID
    move_id: uuid.UUID
    low_move_id: uuid.UUID
    replen_id: uuid.UUID
    plan_id: uuid.UUID
    infeasible_plan_id: uuid.UUID
    noroute_plan_id: uuid.UUID
    snapshot_id: uuid.UUID
    other_snapshot_id: uuid.UUID
    unsealed_snapshot_id: uuid.UUID
    other_org_snapshot_id: uuid.UUID
    route_move_id: uuid.UUID
    route_plan_id: uuid.UUID
    connector_id: uuid.UUID
    batch_id: uuid.UUID
    evidence_id: uuid.UUID
    voucher_id: uuid.UUID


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


def _post(
    world: World,
    account: str,
    path: str,
    body: dict[str, Any],
    key: str | None = None,
    *,
    org_code: str = "HQ",
) -> httpx.Response:
    seeded = world.seeded
    headers: dict[str, str] = {"Idempotency-Key": key or f"k-{uuid.uuid4().hex}"}
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _get(
    world: World,
    account: str,
    path: str,
    *,
    org_code: str = "HQ",
) -> httpx.Response:
    seeded = world.seeded
    return call(
        "GET",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _make_snapshot(
    seeded: Seeded, org_code: str, batch_id: uuid.UUID, *, sealed: bool
) -> uuid.UUID:
    snapshot_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', 'manifest-1', 'archive-1', 'building')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(snapshot_id),
            "org": str(seeded.orgs[org_code]),
            "cutoff": datetime.now(UTC),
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
            {
                "t": str(seeded.tenant_id),
                "snap": str(snapshot_id),
                "batch": str(batch_id),
            },
        )
        _run(
            seeded,
            "UPDATE gov.snapshot SET state = 'sealed' WHERE tenant_id = :t AND id = :id",
            {"t": str(seeded.tenant_id), "id": str(snapshot_id)},
        )
    return snapshot_id


def _make_batch(seeded: Seeded, org_code: str, *, state: str) -> tuple[uuid.UUID, uuid.UUID]:
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'WMS', :scope, 'vault://demo/wms', 'hourly', 0)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(connector_id),
            "org": str(seeded.orgs[org_code]),
            "scope": f"scope-{connector_id.hex[:8]}",
        },
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, :chk, 1, 10, 10, :actual, :state)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(batch_id),
            "conn": str(connector_id),
            "chk": f"chk-{batch_id.hex[:8]}",
            "actual": 10 if state == "ready" else 0,
            "state": state,
        },
    )
    return connector_id, batch_id


def _make_evidence(seeded: Seeded, org_code: str) -> uuid.UUID:
    file_id = uuid.uuid4()
    now = datetime.now(UTC)
    _run(
        seeded,
        """
        INSERT INTO gov.file_ref
          (tenant_id, id, org_id, object_key, digest, classification, retain_until, legal_hold)
        VALUES (:t, :id, :org, :key, 'sha256:demo', 'internal', :retain, false)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(file_id),
            "org": str(seeded.orgs[org_code]),
            "key": f"{seeded.tenant_id}/{seeded.orgs[org_code]}/{file_id}",
            "retain": (now + timedelta(days=30)).date(),
        },
    )
    _run(
        seeded,
        """
        INSERT INTO gov.job
          (tenant_id, org_id, actor_id, job_key, kind, state, attempts)
        VALUES (:t, :org, :actor, :key, 'files.scan', 'succeeded', 1)
        """,
        {
            "t": str(seeded.tenant_id),
            "org": str(seeded.orgs[org_code]),
            "actor": str(seeded.people["applicant"]),
            "key": f"files.scan:{file_id}",
        },
    )
    return file_id


def _insert_move(world: World, *, ref_no: str | None = None, qty: str = "100") -> uuid.UUID:
    ref = ref_no or f"MV-{uuid.uuid4().hex[:6]}"
    return _run(
        world.seeded,
        """
        INSERT INTO logi.move
          (tenant_id, origin_id, target_id, material_id, ref_no, qty, shipped, received)
        VALUES (:t, :origin, :dest, :mat, :ref, :qty, 0, 0)
        RETURNING id
        """,
        {
            "t": str(world.seeded.tenant_id),
            "origin": str(world.origin_id),
            "dest": str(world.dest_id),
            "mat": str(world.material_id),
            "ref": ref,
            "qty": qty,
        },
    )


@pytest.fixture
def world(app_database: Engine, api_runtime: None) -> World:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("applicant", "approver1", "approver2", "finance", "viewer", "outsider"):
        seeded.create_person(person)
    exec_actions = [
        "approvals.read",
        "approvals.submit",
        "approvals.withdraw",
        "approvals.vote",
        "actions.read",
        "actions.status",
        "actions.execute",
        "actions.reconcile",
        "actions.reverse",
        "actions.attach",
        "events.actions",
        "events.transfers",
        "events.receipts",
        "events.inspection",
    ]
    seeded.grant("applicant", "HQ", "planner_applicant", exec_actions, ["*"])
    seeded.grant("approver1", "HQ", "director_l1", exec_actions, ["*"])
    seeded.grant("approver2", "HQ", "director_l2", exec_actions, ["*"])
    seeded.grant(
        "finance",
        "HQ",
        "finance_manager",
        ["approvals.read", "actions.read", "actions.status", "actions.attach"],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "auditor", ["approvals.read", "actions.read"], ["*"])
    seeded.grant("outsider", "OTHER", "other_admin", ["*.*"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    now = datetime.now(UTC)

    _ready_conn, ready_batch = _make_batch(seeded, "HQ", state="ready")
    event_connector, event_batch = _make_batch(seeded, "HQ", state="loading")

    snapshot_id = _make_snapshot(seeded, "HQ", ready_batch, sealed=True)
    other_snapshot_id = _make_snapshot(seeded, "HQ", ready_batch, sealed=True)
    unsealed_snapshot_id = _make_snapshot(seeded, "HQ", ready_batch, sealed=False)
    other_org_snapshot_id = _make_snapshot(seeded, "OTHER", ready_batch, sealed=True)

    origin_id = uuid.uuid4()
    dest_id = uuid.uuid4()
    for site_id, code in ((origin_id, "WH-ORIGIN"), (dest_id, "WH-DEST")):
        _run(
            seeded,
            """
            INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
            VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
            """,
            {"t": t, "id": str(site_id), "org": hq, "code": f"{code}-{site_id.hex[:4]}"},
        )
    material_id = uuid.uuid4()
    low_material_id = uuid.uuid4()
    for mat_id, code in ((material_id, "MAT-001"), (low_material_id, "MAT-LOW")):
        _run(
            seeded,
            """
            INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
            VALUES (:t, :id, :code, 'EA', 'chip', :vf)
            """,
            {"t": t, "id": str(mat_id), "code": f"{code}-{mat_id.hex[:4]}", "vf": now - timedelta(days=1)},
        )
    _run(
        seeded,
        """
        INSERT INTO logi.stock
          (tenant_id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
        VALUES (:t, :site, :mat, 'A1', 'L1', 200, 10, 20, 1)
        """,
        {"t": t, "site": str(origin_id), "mat": str(material_id)},
    )
    _run(
        seeded,
        """
        INSERT INTO logi.stock
          (tenant_id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
        VALUES (:t, :site, :mat, 'A1', 'L1', 10, 0, 0, 1)
        """,
        {"t": t, "site": str(origin_id), "mat": str(low_material_id)},
    )

    def insert_move(mid, material, ref, qty="100"):
        _run(
            seeded,
            """
            INSERT INTO logi.move
              (tenant_id, id, origin_id, target_id, material_id, ref_no, qty, shipped, received)
            VALUES (:t, :id, :origin, :dest, :mat, :ref, :qty, 0, 0)
            """,
            {
                "t": t,
                "id": str(mid),
                "origin": str(origin_id),
                "dest": str(dest_id),
                "mat": str(material),
                "ref": ref,
                "qty": qty,
            },
        )

    move_id = uuid.uuid4()
    low_move_id = uuid.uuid4()
    insert_move(move_id, material_id, "MV-001")
    insert_move(low_move_id, low_material_id, "MV-LOW")

    due = now + timedelta(days=7)
    replen_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.replen
          (tenant_id, id, material_id, site_id, qty, min_qty, pack_size, due_at, snapshot_id)
        VALUES (:t, :id, :mat, :site, 150, 100, 50, :due, :snap)
        """,
        {
            "t": t,
            "id": str(replen_id),
            "mat": str(material_id),
            "site": str(dest_id),
            "due": due,
            "snap": str(snapshot_id),
        },
    )

    def insert_route(route_id, level, min_amt, max_amt, steps, valid_from):
        _run(
            seeded,
            """
            INSERT INTO gov.route
              (tenant_id, id, org_id, level, min_amt, max_amt, currency, steps, valid_from)
            VALUES (:t, :id, :org, :level, :min_amt, :max_amt, 'CNY',
                    CAST(:steps AS jsonb), :vf)
            """,
            {
                "t": t,
                "id": str(route_id),
                "org": hq,
                "level": level,
                "min_amt": min_amt,
                "max_amt": max_amt,
                "steps": steps,
                "vf": valid_from,
            },
        )

    route_move_id = uuid.uuid4()
    route_plan_id = uuid.uuid4()
    insert_route(route_move_id, 1, "0", None, "[1, 2]", now - timedelta(days=1))
    insert_route(route_plan_id, 2, "0", "200000", "[1]", now - timedelta(days=1))

    def make_plan(level: int, feasible: bool, cost: str) -> uuid.UUID:
        risk_id = uuid.uuid4()
        scene_id = uuid.uuid4()
        plan_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, fingerprint, level, detected_at, state)
            VALUES (:t, :id, :org, :fp, :level, :det, 'open')
            """,
            {"t": t, "id": str(risk_id), "org": hq, "fp": f"fp-{risk_id.hex[:8]}", "level": level, "det": now},
        )
        _run(
            seeded,
            """
            INSERT INTO decide.scene
              (tenant_id, id, risk_id, snapshot_id, creator_id, assumptions, limits, base_hash)
            VALUES (:t, :id, :risk, :snap, :creator, '{}', '{}', 'base-1')
            """,
            {
                "t": t,
                "id": str(scene_id),
                "risk": str(risk_id),
                "snap": str(snapshot_id),
                "creator": str(seeded.people["applicant"]),
            },
        )
        _run(
            seeded,
            """
            INSERT INTO decide.plan
              (tenant_id, id, scene_id, seq, cost, currency, affected, shortage, feasible)
            VALUES (:t, :id, :scene, 1, :cost, 'CNY', '[]', 0, :feasible)
            """,
            {
                "t": t,
                "id": str(plan_id),
                "scene": str(scene_id),
                "cost": cost,
                "feasible": feasible,
            },
        )
        return plan_id

    plan_id = make_plan(2, True, "50000")
    infeasible_plan_id = make_plan(2, False, "10000")
    noroute_plan_id = make_plan(7, True, "50000")

    evidence_id = _make_evidence(seeded, "HQ")
    voucher_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO fin.voucher
          (tenant_id, id, org_id, period, ref_no, seq, item, amount, currency, used)
        VALUES (:t, :id, :org, :period, 'VCH-001', 1, 'logistics', 1000, 'CNY', 0)
        """,
        {
            "t": t,
            "id": str(voucher_id),
            "org": hq,
            "period": date.today(),
        },
    )
    del other
    return World(
        seeded=seeded,
        origin_id=origin_id,
        dest_id=dest_id,
        material_id=material_id,
        move_id=move_id,
        low_move_id=low_move_id,
        replen_id=replen_id,
        plan_id=plan_id,
        infeasible_plan_id=infeasible_plan_id,
        noroute_plan_id=noroute_plan_id,
        snapshot_id=snapshot_id,
        other_snapshot_id=other_snapshot_id,
        unsealed_snapshot_id=unsealed_snapshot_id,
        other_org_snapshot_id=other_org_snapshot_id,
        route_move_id=route_move_id,
        route_plan_id=route_plan_id,
        connector_id=event_connector,
        batch_id=event_batch,
        evidence_id=evidence_id,
        voucher_id=voucher_id,
    )


def _event_base(
    world: World,
    *,
    event_key: str | None = None,
    external_key: str | None = None,
    rev: int = 1,
) -> dict[str, Any]:
    return {
        "connector_id": str(world.connector_id),
        "batch_id": str(world.batch_id),
        "event_key": event_key or f"evt-{uuid.uuid4().hex}",
        "external_key": external_key or f"ext-{uuid.uuid4().hex}",
        "rev": rev,
        "occurred_at": datetime.now(UTC).isoformat(),
    }


def _submit_move(
    world: World,
    move_id: uuid.UUID,
    *,
    digest: str = "digest-move-1",
    snapshot_id: uuid.UUID | None = None,
) -> httpx.Response:
    return _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "move",
            "subject_id": str(move_id),
            "subject_version": 1,
            "digest": digest,
            "snapshot_id": str(snapshot_id or world.snapshot_id),
        },
    )


def _vote(
    world: World,
    account: str,
    approval_id: str,
    version: int,
    step: int,
    *,
    digest: str = "digest-move-1",
    verdict: str = "approve",
) -> httpx.Response:
    return _post(
        world,
        account,
        "/api/approvals/vote",
        {
            "id": approval_id,
            "expected_version": version,
            "step": step,
            "verdict": verdict,
            "digest": digest,
            "reason": "核对无误" if verdict == "approve" else "依据不足",
        },
    )


def _actions_for(seeded: Seeded, approval_id: str) -> list[dict[str, Any]]:
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        rows = conn.execute(
            text(
                """
                SELECT id::text, request_key, target, seq, payload, state, row_ver
                FROM decide.action
                WHERE tenant_id = :t AND approval_id = :approval
                ORDER BY seq
                """
            ),
            {"t": str(seeded.tenant_id), "approval": approval_id},
        ).mappings().all()
    return [dict(row) for row in rows]


def _approve_move_actions(
    world: World, move_id: uuid.UUID, *, digest: str = "digest-move-1"
) -> tuple[str, list[dict[str, Any]]]:
    submitted = _submit_move(world, move_id, digest=digest)
    assert submitted.status_code == 201, submitted.text
    approval = submitted.json()
    first = _vote(world, "approver1", approval["id"], approval["row_ver"], 1, digest=digest)
    assert first.status_code == 200, first.text
    second = _vote(world, "approver2", approval["id"], first.json()["row_ver"], 2, digest=digest)
    assert second.status_code == 200, second.text
    assert second.json()["state"] == "approved"
    return approval["id"], _actions_for(world.seeded, approval["id"])


def _ack_success(
    world: World, request_key: str, *, state: str = "success", ext: str | None = None
) -> httpx.Response:
    external = ext or f"WMS-{uuid.uuid4().hex}"
    body = _event_base(world)
    body.update(
        {
            "request_key": request_key,
            "external": external,
            "state": state,
            "evidence_id": str(world.evidence_id),
        }
    )
    return _post(world, "applicant", "/api/events/actions", body)


def _transfer(
    world: World, action: dict[str, Any], move_id: uuid.UUID, kind: str, qty: str
) -> httpx.Response:
    body = _event_base(world)
    body.update(
        {
            "request_key": action["request_key"],
            "evidence_id": str(world.evidence_id),
            "move_id": str(move_id),
            "kind": kind,
            "qty": qty,
        }
    )
    return _post(world, "applicant", "/api/events/transfers", body)


# ---------------------------------------------------------------------------
# 审批规则
# ---------------------------------------------------------------------------


def test_approval_route_validation_snapshot_and_self_approval(world: World) -> None:
    # 未匹配审批链阻断提交
    noroute = _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "plan",
            "subject_id": str(world.noroute_plan_id),
            "subject_version": 1,
            "digest": "digest-noroute",
            "snapshot_id": str(world.snapshot_id),
        },
    )
    body = expected_problem(noroute, 422, "RULE_FAILED")
    assert "审批链" in body["message"]

    # 不可行方案禁止提交审批
    infeasible = _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "plan",
            "subject_id": str(world.infeasible_plan_id),
            "subject_version": 1,
            "digest": "digest-infeasible",
            "snapshot_id": str(world.snapshot_id),
        },
    )
    expected_problem(infeasible, 422, "RULE_FAILED")

    # 未封存 / 跨组织 / 与方案不一致快照拒绝
    for snapshot_id, needle in (
        (world.unsealed_snapshot_id, "封存"),
        (world.other_org_snapshot_id, "不属于授权组织"),
        (world.other_snapshot_id, "不一致"),
    ):
        rejected = _post(
            world,
            "applicant",
            "/api/approvals/submit",
            {
                "subject_type": "plan",
                "subject_id": str(world.plan_id),
                "subject_version": 1,
                "digest": "digest-plan-1",
                "snapshot_id": str(snapshot_id),
            },
        )
        problem = expected_problem(rejected, 422, "RULE_FAILED")
        assert needle in problem["message"]

    # 版本过期拒绝
    stale = _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "move",
            "subject_id": str(world.move_id),
            "subject_version": 9,
            "digest": "digest-stale",
            "snapshot_id": str(world.snapshot_id),
        },
    )
    expected_problem(stale, 409, "CONFLICT")

    # 正常提交：重复同摘要返回原单
    submitted = _submit_move(world, world.move_id)
    assert submitted.status_code == 201, submitted.text
    approval = submitted.json()
    assert approval["state"] == "pending"
    duplicate = _submit_move(world, world.move_id)
    assert duplicate.status_code == 201
    assert duplicate.json()["id"] == approval["id"]
    diff_digest = _submit_move(world, world.move_id, digest="digest-other")
    expected_problem(diff_digest, 409, "CONFLICT")

    # 非申请人不能撤回
    forbidden_withdraw = _post(
        world,
        "approver1",
        "/api/approvals/withdraw",
        {"id": approval["id"], "expected_version": approval["row_ver"], "reason": "测试"},
    )
    expected_problem(forbidden_withdraw, 403, "DENIED")

    # 申请人自批被拒绝并留审计
    self_vote = _vote(world, "applicant", approval["id"], approval["row_ver"], 1)
    expected_problem(self_vote, 403, "DENIED")
    denied = [r for r in world.seeded.audit_rows() if r["decision"] == "deny"]
    assert any(
        r["operation"] == "approvals.vote" and "申请人不能审批本人申请" in r["reason"]
        for r in denied
    )

    # 摘要不一致、跳步均拒绝
    wrong_digest = _vote(
        world, "approver1", approval["id"], approval["row_ver"], 1, digest="digest-bad"
    )
    expected_problem(wrong_digest, 409, "CONFLICT")
    skip_step = _vote(world, "approver1", approval["id"], approval["row_ver"], 2)
    expected_problem(skip_step, 422, "RULE_FAILED")
    wrong_version = _vote(world, "approver1", approval["id"], approval["row_ver"] + 5, 1)
    expected_problem(wrong_version, 409, "CONFLICT")

    # 第一级通过后仍待审批，同一审批人重复表决拒绝
    step1 = _vote(world, "approver1", approval["id"], approval["row_ver"], 1)
    assert step1.status_code == 200, step1.text
    assert step1.json()["state"] == "pending"
    repeat = _vote(world, "approver1", approval["id"], step1.json()["row_ver"], 1)
    expected_problem(repeat, 409, "CONFLICT")
    # 仅表决一步不会生成动作
    assert _actions_for(world.seeded, approval["id"]) == []

    # 第二级通过生成调拨发件箱 4 条动作
    step2 = _vote(world, "approver2", approval["id"], step1.json()["row_ver"], 2)
    assert step2.status_code == 200, step2.text
    assert step2.json()["state"] == "approved"
    actions = _actions_for(world.seeded, approval["id"])
    assert [a["seq"] for a in actions] == [1, 2, 3, 4]
    assert [a["request_key"] for a in actions] == [
        f"MOVE-MV-001-0{i}" for i in range(1, 5)
    ]
    assert all(a["state"] == "ready" and a["target"] == "WMS" for a in actions)

    # 审批列表仅本组织可见
    listed = _get(world, "viewer", "/api/approvals")
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert any(item["id"] == approval["id"] for item in items)
    other = _get(world, "outsider", "/api/approvals", org_code="OTHER")
    assert other.status_code == 200
    assert other.json()["items"] == []


def test_overlapping_routes_block_submission(world: World) -> None:
    _run(
        world.seeded,
        """
        INSERT INTO gov.route
          (tenant_id, id, org_id, level, min_amt, max_amt, currency, steps, valid_from)
        VALUES (:t, :id, :org, 1, 0, 100000, 'CNY', '[1]'::jsonb, :vf)
        """,
        {
            "t": str(world.seeded.tenant_id),
            "id": str(uuid.uuid4()),
            "org": str(world.seeded.orgs["HQ"]),
            "vf": datetime.now(UTC) - timedelta(days=2),
        },
    )
    move_id = _insert_move(world)
    rejected = _submit_move(world, move_id)
    body = expected_problem(rejected, 422, "RULE_FAILED")
    assert "重叠" in body["message"]


def test_expired_approval_cannot_be_voted(world: World) -> None:
    approval_id = uuid.uuid4()
    _run(
        world.seeded,
        """
        INSERT INTO decide.approval
          (tenant_id, id, move_id, route_id, applicant_id, digest, chain, state, expires_at)
        VALUES (:t, :id, :move, :route, :applicant, 'digest-expired', '[1, 2]'::jsonb,
                'pending', :exp)
        """,
        {
            "t": str(world.seeded.tenant_id),
            "id": str(approval_id),
            "move": str(world.move_id),
            "route": str(world.route_move_id),
            "applicant": str(world.seeded.people["applicant"]),
            "exp": datetime.now(UTC) - timedelta(hours=1),
        },
    )
    response = _vote(
        world, "approver1", str(approval_id), 1, 1, digest="digest-expired"
    )
    body = expected_problem(response, 409, "CONFLICT")
    assert "过期" in body["message"]


def test_withdraw_and_reject_flow(world: World) -> None:
    move_id = _insert_move(world)
    submitted = _submit_move(world, move_id)
    assert submitted.status_code == 201
    approval = submitted.json()

    withdrawn = _post(
        world,
        "applicant",
        "/api/approvals/withdraw",
        {"id": approval["id"], "expected_version": approval["row_ver"], "reason": "补充资料"},
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["state"] == "void"

    # 已撤回不可再表决；同对象可重新提交新审批单
    vote = _vote(world, "approver1", approval["id"], withdrawn.json()["row_ver"], 1)
    expected_problem(vote, 409, "CONFLICT")
    resubmitted = _submit_move(world, move_id)
    assert resubmitted.status_code == 201, resubmitted.text
    second = resubmitted.json()
    assert second["id"] != approval["id"]

    reject = _vote(
        world, "approver1", second["id"], second["row_ver"], 1, verdict="reject"
    )
    assert reject.status_code == 200, reject.text
    assert reject.json()["state"] == "rejected"
    assert _actions_for(world.seeded, second["id"]) == []
    after_reject = _vote(world, "approver2", second["id"], reject.json()["row_ver"], 2)
    expected_problem(after_reject, 409, "CONFLICT")


# ---------------------------------------------------------------------------
# 执行、回执与外部实物流
# ---------------------------------------------------------------------------


def test_execute_receipt_status_transfer_receipt_and_inspection(world: World) -> None:
    approval_id, actions = _approve_move_actions(world, world.move_id)
    dispatch = actions[0]
    # 未发送动作不能先接受回执
    premature = _ack_success(world, dispatch["request_key"])
    expected_problem(premature, 409, "CONFLICT")

    # 只读账号无权执行
    denied = _post(
        world,
        "viewer",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-move-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    expected_problem(denied, 403, "DENIED")

    # 摘要不一致、未封存快照拒绝
    bad_digest = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-wrong",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    expected_problem(bad_digest, 409, "CONFLICT")
    unsealed = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-move-1",
            "seq": 1,
            "snapshot_id": str(world.unsealed_snapshot_id),
        },
    )
    expected_problem(unsealed, 422, "RULE_FAILED")

    exec_body = {
        "approval_id": approval_id,
        "digest": "digest-move-1",
        "seq": 1,
        "snapshot_id": str(world.snapshot_id),
    }
    key = f"exec-{uuid.uuid4().hex}"
    first = _post(world, "applicant", "/api/actions/execute", exec_body, key)
    assert first.status_code == 202, first.text
    replay = _post(world, "applicant", "/api/actions/execute", exec_body, key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == first.json()["job_id"]
    again = _post(world, "applicant", "/api/actions/execute", exec_body)
    expected_problem(again, 409, "CONFLICT")
    assert _actions_for(world.seeded, approval_id)[0]["state"] == "sent"
    outbox_count = _run(
        world.seeded,
        "SELECT count(*) FROM gov.outbox WHERE tenant_id = :t AND topic = 'actions.dispatched'",
        {"t": str(world.seeded.tenant_id)},
    )
    assert outbox_count >= 1

    # 外部成功状态统一映射为 success → done，重复投递 duplicate
    ack_body = _event_base(world, event_key=f"ack-evt-{uuid.uuid4().hex}")
    ack_body.update(
        {
            "request_key": dispatch["request_key"],
            "external": "WMS-CONF-001",
            "state": "completed",
            "evidence_id": str(world.evidence_id),
        }
    )
    acked = _post(world, "applicant", "/api/events/actions", ack_body)
    assert acked.status_code == 200, acked.text
    assert acked.json()["disposition"] == "applied"
    duplicate = _post(world, "applicant", "/api/events/actions", ack_body)
    assert duplicate.status_code == 200
    assert duplicate.json()["disposition"] == "duplicate"
    assert _actions_for(world.seeded, approval_id)[0]["state"] == "done"

    status = _get(world, "applicant", f"/api/actions/{dispatch['id']}/status")
    assert status.status_code == 200, status.text
    status_body = status.json()
    assert status_body["state"] == "done"
    assert status_body["external"] == "WMS-CONF-001"
    assert status_body["rev"] == 1

    # 登记仓储实物流：累计不超过动作授权量，并推进调拨已发量
    transfer1 = _transfer(world, dispatch, world.move_id, "dispatch", "40")
    assert transfer1.status_code == 200, transfer1.text
    assert transfer1.json()["disposition"] == "applied"
    transfer2 = _transfer(world, dispatch, world.move_id, "dispatch", "60")
    assert transfer2.status_code == 200, transfer2.text
    over_transfer = _transfer(world, dispatch, world.move_id, "dispatch", "1")
    expected_problem(over_transfer, 422, "RULE_FAILED")
    # 未完成动作不可登记实物流
    not_done = _transfer(world, actions[1], world.move_id, "loss", "5")
    expected_problem(not_done, 422, "RULE_FAILED")
    shipped = _run(
        world.seeded,
        "SELECT shipped FROM logi.move WHERE tenant_id = :t AND id = :id",
        {"t": str(world.seeded.tenant_id), "id": str(world.move_id)},
    )
    assert str(shipped) == "100.000000"

    # 收货：累计实收不可超过发货
    receipt_time = datetime.now(UTC)
    receipt1_id = uuid.uuid4()
    r1_body = _event_base(world, external_key=f"RCV-{uuid.uuid4().hex}")
    r1_body.update(
        {
            "move_id": str(world.move_id),
            "qty": "60",
            "released": "0",
            "rejected": "0",
            "received_at": receipt_time.isoformat(),
        }
    )
    r1 = _post(world, "applicant", "/api/events/receipts", r1_body)
    assert r1.status_code == 200, r1.text
    assert r1.json()["disposition"] == "applied"
    r2_body = _event_base(world, external_key=f"RCV-{uuid.uuid4().hex}")
    r2_body.update(
        {
            "move_id": str(world.move_id),
            "qty": "30",
            "released": "0",
            "rejected": "0",
            "received_at": receipt_time.isoformat(),
        }
    )
    r2 = _post(world, "applicant", "/api/events/receipts", r2_body)
    assert r2.status_code == 200, r2.text
    r3_body = _event_base(world, external_key=f"RCV-{uuid.uuid4().hex}")
    r3_body.update(
        {
            "move_id": str(world.move_id),
            "qty": "20",
            "released": "0",
            "rejected": "0",
            "received_at": receipt_time.isoformat(),
        }
    )
    r3 = _post(world, "applicant", "/api/events/receipts", r3_body)
    expected_problem(r3, 422, "RULE_FAILED")
    # 一次性放行但未给放行时刻拒绝
    bad_release = _event_base(world, external_key=f"RCV-{uuid.uuid4().hex}")
    bad_release.update(
        {
            "move_id": str(world.move_id),
            "qty": "5",
            "released": "5",
            "rejected": "0",
            "received_at": receipt_time.isoformat(),
        }
    )
    expected_problem(
        _post(world, "applicant", "/api/events/receipts", bad_release), 422, "RULE_FAILED"
    )
    received = _run(
        world.seeded,
        "SELECT received FROM logi.move WHERE tenant_id = :t AND id = :id",
        {"t": str(world.seeded.tenant_id), "id": str(world.move_id)},
    )
    assert str(received) == "90.000000"
    # 超额失败事件不得留下原始事件
    raw_count = _run(
        world.seeded,
        "SELECT count(*) FROM gov.raw_event WHERE tenant_id = :t AND object_key = :obj",
        {"t": str(world.seeded.tenant_id), "obj": f"logi.move:{world.move_id}"},
    )
    assert raw_count == 4

    receipt_row_id = _run(
        world.seeded,
        "SELECT id FROM logi.receipt WHERE tenant_id = :t AND external = :ext",
        {"t": str(world.seeded.tenant_id), "ext": r1_body["external_key"]},
    )
    assert receipt_row_id is not None
    del receipt1_id

    # 质量放行：累计放行+拒收不可超过实收，且不可回退
    release_time = receipt_time + timedelta(minutes=10)
    ins_body = _event_base(world, external_key=f"INS-{uuid.uuid4().hex}")
    ins_body.update(
        {
            "receipt_id": str(receipt_row_id),
            "released": "40",
            "rejected": "10",
            "released_at": release_time.isoformat(),
        }
    )
    ins1 = _post(world, "applicant", "/api/events/inspection", ins_body)
    assert ins1.status_code == 200, ins1.text
    assert ins1.json()["disposition"] == "applied"
    receipt_state = _run(
        world.seeded,
        "SELECT released, rejected FROM logi.receipt WHERE tenant_id = :t AND id = :id",
        {"t": str(world.seeded.tenant_id), "id": str(receipt_row_id)},
    )
    # scalar_one_or_none returns first column for multi-column row
    assert str(receipt_state) == "40.000000"
    back = _event_base(world, external_key=f"INS-{uuid.uuid4().hex}")
    back.update(
        {
            "receipt_id": str(receipt_row_id),
            "released": "30",
            "rejected": "10",
            "released_at": release_time.isoformat(),
        }
    )
    expected_problem(_post(world, "applicant", "/api/events/inspection", back), 422, "RULE_FAILED")
    over = _event_base(world, external_key=f"INS-{uuid.uuid4().hex}")
    over.update(
        {
            "receipt_id": str(receipt_row_id),
            "released": "50",
            "rejected": "20",
            "released_at": release_time.isoformat(),
        }
    )
    expected_problem(_post(world, "applicant", "/api/events/inspection", over), 422, "RULE_FAILED")
    ins_body2 = _event_base(world, external_key=f"INS-{uuid.uuid4().hex}")
    ins_body2.update(
        {
            "receipt_id": str(receipt_row_id),
            "released": "40",
            "rejected": "20",
            "released_at": release_time.isoformat(),
        }
    )
    ins2 = _post(world, "applicant", "/api/events/inspection", ins_body2)
    assert ins2.status_code == 200, ins2.text


def test_unknown_reconcile_and_failed_action(world: World) -> None:
    approval_id, actions = _approve_move_actions(world, world.move_id)
    dispatch = actions[0]
    executed = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-move-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    assert executed.status_code == 202, executed.text
    unknown = _ack_success(world, dispatch["request_key"], state="pending")
    assert unknown.status_code == 200, unknown.text
    assert _actions_for(world.seeded, approval_id)[0]["state"] == "unknown"

    # 结果未知：禁止直接重发，先查证原单
    resend = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-move-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    expected_problem(resend, 409, "CONFLICT")
    action = _actions_for(world.seeded, approval_id)[0]
    reconciled = _post(
        world,
        "applicant",
        "/api/actions/reconcile",
        {
            "id": action["id"],
            "expected_version": int(action["row_ver"]),
            "reason": "核对仓储原单",
        },
    )
    assert reconciled.status_code == 202, reconciled.text
    stale = _post(
        world,
        "applicant",
        "/api/actions/reconcile",
        {
            "id": action["id"],
            "expected_version": int(action["row_ver"]) - 1,
            "reason": "核对仓储原单",
        },
    )
    expected_problem(stale, 409, "CONFLICT")
    failed = _ack_success(world, dispatch["request_key"], state="error")
    assert failed.status_code == 200, failed.text
    assert _actions_for(world.seeded, approval_id)[0]["state"] == "failed"
    # 失败动作不可再查证或发送
    after_fail = _post(
        world,
        "applicant",
        "/api/actions/reconcile",
        {
            "id": action["id"],
            "expected_version": int(action["row_ver"]) + 2,
            "reason": "再次核对",
        },
    )
    expected_problem(after_fail, 422, "RULE_FAILED")


def test_execute_revalidates_stock_after_approval(world: World) -> None:
    approval_id, actions = _approve_move_actions(world, world.low_move_id)
    blocked = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-move-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    body = expected_problem(blocked, 422, "RULE_FAILED")
    assert "库存" in body["message"]
    assert actions[0]["state"] == "ready"
    # 未发送不占用/扣减库存
    free = _run(
        world.seeded,
        "SELECT good - blocked - reserved FROM logi.stock "
        "WHERE tenant_id = :t AND material_id = :mat",
        {"t": str(world.seeded.tenant_id), "mat": str(_low_material(world))},
    )
    assert str(free) == "10.000000"


def _low_material(world: World) -> uuid.UUID:
    return _run(
        world.seeded,
        "SELECT material_id FROM logi.move WHERE tenant_id = :t AND id = :id",
        {"t": str(world.seeded.tenant_id), "id": str(world.low_move_id)},
    )


def test_plan_and_replen_actions_generation(world: World) -> None:
    # 方案审批：单级审批，生成 DECISION 动作
    submitted = _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "plan",
            "subject_id": str(world.plan_id),
            "subject_version": 1,
            "digest": "digest-plan-1",
            "snapshot_id": str(world.snapshot_id),
        },
    )
    assert submitted.status_code == 201, submitted.text
    approval = submitted.json()
    voted = _vote(
        world, "approver1", approval["id"], approval["row_ver"], 1, digest="digest-plan-1"
    )
    assert voted.status_code == 200, voted.text
    assert voted.json()["state"] == "approved"
    actions = _actions_for(world.seeded, approval["id"])
    assert len(actions) == 1
    assert actions[0]["request_key"] == f"PLAN-{world.plan_id}-01"
    assert actions[0]["target"] == "DECISION"
    # 方案执行时快照必须与方案快照一致
    wrong_snapshot = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval["id"],
            "digest": "digest-plan-1",
            "seq": 1,
            "snapshot_id": str(world.other_snapshot_id),
        },
    )
    expected_problem(wrong_snapshot, 422, "RULE_FAILED")
    executed = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval["id"],
            "digest": "digest-plan-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    assert executed.status_code == 202, executed.text

    # 补货审批：生成 ERP 动作
    replen_submit = _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "replen",
            "subject_id": str(world.replen_id),
            "subject_version": 1,
            "digest": "digest-replen-1",
            "snapshot_id": str(world.snapshot_id),
        },
    )
    assert replen_submit.status_code == 201, replen_submit.text
    replen_approval = replen_submit.json()
    s1 = _vote(
        world,
        "approver1",
        replen_approval["id"],
        replen_approval["row_ver"],
        1,
        digest="digest-replen-1",
    )
    assert s1.status_code == 200, s1.text
    s2 = _vote(
        world,
        "approver2",
        replen_approval["id"],
        s1.json()["row_ver"],
        2,
        digest="digest-replen-1",
    )
    assert s2.status_code == 200, s2.text
    replen_actions = _actions_for(world.seeded, replen_approval["id"])
    assert len(replen_actions) == 1
    assert replen_actions[0]["request_key"] == f"REPLEN-{world.replen_id}-01"
    assert replen_actions[0]["target"] == "ERP"
    executed_replen = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": replen_approval["id"],
            "digest": "digest-replen-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    assert executed_replen.status_code == 202, executed_replen.text


def test_reverse_and_attach_voucher(world: World) -> None:
    approval_id, actions = _approve_move_actions(world, world.move_id)
    dispatch = actions[0]
    executed = _post(
        world,
        "applicant",
        "/api/actions/execute",
        {
            "approval_id": approval_id,
            "digest": "digest-move-1",
            "seq": 1,
            "snapshot_id": str(world.snapshot_id),
        },
    )
    assert executed.status_code == 202, executed.text
    acked = _ack_success(world, dispatch["request_key"])
    assert acked.status_code == 200, acked.text
    done_action = _actions_for(world.seeded, approval_id)[0]
    version = int(done_action["row_ver"])

    # 准备独立已批准审批用于冲正授权
    replen_submit = _post(
        world,
        "applicant",
        "/api/approvals/submit",
        {
            "subject_type": "replen",
            "subject_id": str(world.replen_id),
            "subject_version": 1,
            "digest": "digest-replen-rev",
            "snapshot_id": str(world.snapshot_id),
        },
    )
    replen_approval = replen_submit.json()
    r1 = _vote(
        world,
        "approver1",
        replen_approval["id"],
        replen_approval["row_ver"],
        1,
        digest="digest-replen-rev",
    )
    r2 = _vote(
        world,
        "approver2",
        replen_approval["id"],
        r1.json()["row_ver"],
        2,
        digest="digest-replen-rev",
    )
    assert r2.status_code == 200, r2.text

    # 使用原审批本身冲正被拒绝
    same_approval = _post(
        world,
        "applicant",
        "/api/actions/reverse",
        {
            "id": done_action["id"],
            "expected_version": version,
            "approval_id": approval_id,
            "reason": "同单冲正",
        },
    )
    expected_problem(same_approval, 422, "RULE_FAILED")
    # 版本不一致拒绝
    stale = _post(
        world,
        "applicant",
        "/api/actions/reverse",
        {
            "id": done_action["id"],
            "expected_version": version + 3,
            "approval_id": replen_approval["id"],
            "reason": "冲正",
        },
    )
    expected_problem(stale, 409, "CONFLICT")
    # 未过账动作不能冲正
    ready_action = _actions_for(world.seeded, approval_id)[1]
    not_done = _post(
        world,
        "applicant",
        "/api/actions/reverse",
        {
            "id": ready_action["id"],
            "expected_version": int(ready_action["row_ver"]),
            "approval_id": replen_approval["id"],
            "reason": "冲正",
        },
    )
    expected_problem(not_done, 422, "RULE_FAILED")

    reversed_resp = _post(
        world,
        "applicant",
        "/api/actions/reverse",
        {
            "id": done_action["id"],
            "expected_version": version,
            "approval_id": replen_approval["id"],
            "reason": "仓储退回，发起冲正",
        },
    )
    assert reversed_resp.status_code == 202, reversed_resp.text
    reversal_actions = _actions_for(world.seeded, replen_approval["id"])
    assert len(reversal_actions) == 2
    rev_action = reversal_actions[-1]
    assert rev_action["request_key"].startswith(f"REV-{dispatch['request_key']}-")
    assert rev_action["state"] == "ready"
    assert _run(
        world.seeded,
        "SELECT reversal_id::text FROM decide.action WHERE tenant_id = :t AND id = :id",
        {"t": str(world.seeded.tenant_id), "id": rev_action["id"]},
    ) == done_action["id"]
    duplicate_reverse = _post(
        world,
        "applicant",
        "/api/actions/reverse",
        {
            "id": done_action["id"],
            "expected_version": version,
            "approval_id": replen_approval["id"],
            "reason": "重复冲正",
        },
    )
    expected_problem(duplicate_reverse, 409, "CONFLICT")

    # 补交财务凭证：仅更新核算回执，不改变动作完成状态，幂等重放不重复插入
    attach_body = {
        "id": done_action["id"],
        "expected_version": version,
        "voucher_id": str(world.voucher_id),
        "evidence_id": str(world.evidence_id),
    }
    attach_key = f"attach-{uuid.uuid4().hex}"
    attached = _post(world, "finance", "/api/actions/attach", attach_body, attach_key)
    assert attached.status_code == 200, attached.text
    assert attached.json()["state"] == "attached"
    assert attached.json()["row_ver"] == version
    replay = _post(world, "finance", "/api/actions/attach", attach_body, attach_key)
    assert replay.status_code == 200
    ack_count = _run(
        world.seeded,
        "SELECT count(*) FROM decide.ack WHERE tenant_id = :t AND action_id = :id "
        "AND state = 'attached'",
        {"t": str(world.seeded.tenant_id), "id": done_action["id"]},
    )
    assert ack_count == 1
    assert _actions_for(world.seeded, approval_id)[0]["state"] == "done"
    # 未过账动作不能补交凭证
    attach_ready = _post(
        world,
        "finance",
        "/api/actions/attach",
        {
            "id": ready_action["id"],
            "expected_version": int(ready_action["row_ver"]),
            "voucher_id": str(world.voucher_id),
            "evidence_id": str(world.evidence_id),
        },
    )
    expected_problem(attach_ready, 422, "RULE_FAILED")
    # 动作列表按请求号过滤，仅本组织可见
    listed = _get(
        world,
        "viewer",
        f"/api/actions?request_key={dispatch['request_key']}",
    )
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1
    other = _get(world, "outsider", "/api/actions", org_code="OTHER")
    assert other.status_code == 200
    assert other.json()["items"] == []


def test_concurrent_execute_and_receipts_single_effect(world: World) -> None:
    approval_id, actions = _approve_move_actions(world, world.move_id)
    dispatch = actions[0]
    exec_body = {
        "approval_id": approval_id,
        "digest": "digest-move-1",
        "seq": 1,
        "snapshot_id": str(world.snapshot_id),
    }
    same_key = f"conc-{uuid.uuid4().hex}"
    barrier = Barrier(2)

    def execute_same_key() -> httpx.Response:
        barrier.wait(timeout=10)
        return _post(world, "applicant", "/api/actions/execute", exec_body, same_key)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute_same_key(), range(2)))
    assert all(r.status_code == 202 for r in results), [r.text for r in results]
    assert results[0].json()["job_id"] == results[1].json()["job_id"]
    outbox_count = _run(
        world.seeded,
        "SELECT count(*) FROM gov.outbox WHERE tenant_id = :t AND topic = 'actions.dispatched'",
        {"t": str(world.seeded.tenant_id)},
    )
    assert outbox_count == 1

    # 不同幂等键并发重复执行同一动作：只有一个发送成功
    barrier2 = Barrier(2)
    exec_body2 = {**exec_body, "seq": 2}

    def execute_distinct(_index: int) -> httpx.Response:
        barrier2.wait(timeout=10)
        return _post(
            world,
            "applicant",
            "/api/actions/execute",
            exec_body2,
            f"conc-diff-{uuid.uuid4().hex}",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results2 = list(pool.map(execute_distinct, range(2)))
    statuses = sorted(r.status_code for r in results2)
    assert statuses == [202, 409], [r.text for r in results2]
    outbox_for_second = _run(
        world.seeded,
        "SELECT count(*) FROM gov.outbox WHERE tenant_id = :t AND topic = 'actions.dispatched' "
        "AND payload->>'action_id' = :action",
        {"t": str(world.seeded.tenant_id), "action": actions[1]["id"]},
    )
    assert outbox_for_second == 1

    acked = _ack_success(world, dispatch["request_key"])
    assert acked.status_code == 200, acked.text
    transferred = _transfer(world, dispatch, world.move_id, "dispatch", "100")
    assert transferred.status_code == 200, transferred.text

    # 两张并发收货各 60，发货仅 100：只允许一笔入账
    receipt_time = datetime.now(UTC)

    def receive(index: int) -> httpx.Response:
        body = _event_base(world, external_key=f"CONC-RCV-{index}-{uuid.uuid4().hex}")
        body.update(
            {
                "move_id": str(world.move_id),
                "qty": "60",
                "released": "0",
                "rejected": "0",
                "received_at": receipt_time.isoformat(),
            }
        )
        barrier3.wait(timeout=10)
        return _post(world, "applicant", "/api/events/receipts", body)

    barrier3 = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(receive, range(2)))
    assert sorted(r.status_code for r in receipts) == [200, 422], [r.text for r in receipts]
    receipt_count = _run(
        world.seeded,
        "SELECT count(*) FROM logi.receipt WHERE tenant_id = :t AND move_id = :id",
        {"t": str(world.seeded.tenant_id), "id": str(world.move_id)},
    )
    assert receipt_count == 1
    received = _run(
        world.seeded,
        "SELECT received FROM logi.move WHERE tenant_id = :t AND id = :id",
        {"t": str(world.seeded.tenant_id), "id": str(world.move_id)},
    )
    assert str(received) == "60.000000"
