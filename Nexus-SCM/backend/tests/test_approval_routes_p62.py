"""P62 审批流程测试。

覆盖：金额区间端点重叠/缺口阻断配置、步骤校验与循环阻断、跨组织路由试算、
本人自批阻断、代理有效期与到期不能代批、审批人不可用升级队列、代理授权校验、
在途改签保留原链和重新授权记录且原实例置 void、组织隔离/分页/权限校验。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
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


@pytest.fixture
def route_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in (
        "admin",
        "viewer",
        "noperm",
        "finance",
        "applicant",
        "delegate",
        "expired_delegate",
        "unavailable",
        "other_finance",
        "nogrant",
    ):
        seeded.create_person(person)
    seeded.grant(
        "admin",
        "HQ",
        "approval_admin",
        [
            "approval-routes.read",
            "approval-routes.configure",
            "approval-routes.preview",
            "approval-routes.delegate",
            "approval-routes.reroute",
            "jobs.read",
        ],
        ["*"],
    )
    seeded.grant(
        "admin",
        "OTHER",
        "approval_admin_other",
        [
            "approval-routes.read",
            "approval-routes.configure",
            "approval-routes.preview",
            "approval-routes.delegate",
            "approval-routes.reroute",
            "jobs.read",
        ],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "approval_viewer", ["approval-routes.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("finance", "HQ", "finance_manager", ["approval-routes.preview"], ["*"])
    seeded.grant("applicant", "HQ", "planner", ["approval-routes.preview"], ["*"])
    seeded.grant("applicant", "OTHER", "planner_other", ["approval-routes.preview"], ["*"])
    seeded.grant("delegate", "HQ", "operator", ["approval-routes.preview"], ["*"])
    seeded.grant("unavailable", "HQ", "risk_reviewer", ["approval-routes.preview"], ["*"])
    seeded.grant("other_finance", "OTHER", "finance_manager", ["approval-routes.preview"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    other = str(seeded.orgs["OTHER"])
    now = datetime.now(UTC)
    _run(
        seeded,
        "UPDATE gov.person SET state = 'disabled' WHERE tenant_id = :t AND id = :id",
        {"t": t, "id": str(seeded.people["unavailable"])},
    )
    grant_rows = seeded.engine.connect()
    try:
        with seeded.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": t},
            )
            finance_grant = conn.execute(
                text(
                    """
                    SELECT id FROM gov.role_grant
                    WHERE tenant_id = :t AND person_id = :p AND org_id = :o AND role_code = 'finance_manager'
                    """
                ),
                {"t": t, "p": str(seeded.people["finance"]), "o": hq},
            ).scalar_one()
            other_finance_grant = conn.execute(
                text(
                    """
                    SELECT id FROM gov.role_grant
                    WHERE tenant_id = :t AND person_id = :p AND org_id = :o AND role_code = 'finance_manager'
                    """
                ),
                {"t": t, "p": str(seeded.people["other_finance"]), "o": other},
            ).scalar_one()
    finally:
        grant_rows.close()

    # 用于在途改签的补货申请对象
    snapshot_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.snapshot
          (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
        VALUES (:t, :id, :org, :cutoff, 'v1', 'manifest-ar', 'archive-ar', 'building')
        """,
        {"t": t, "id": str(snapshot_id), "org": hq, "cutoff": now},
    )
    material_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'MAT-P62', 'EA', 'FAM', :vf)
        """,
        {"t": t, "id": str(material_id), "vf": now - timedelta(days=30)},
    )
    site_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
        VALUES (:t, :id, :org, 'SITE-P62', 'WH', 'Asia/Shanghai', 'D')
        """,
        {"t": t, "id": str(site_id), "org": hq},
    )
    replen_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO logi.replen
          (tenant_id, id, material_id, site_id, qty, min_qty, pack_size, due_at, snapshot_id)
        VALUES (:t, :id, :mat, :site, 10, 1, 1, :due, :snap)
        """,
        {
            "t": t,
            "id": str(replen_id),
            "mat": str(material_id),
            "site": str(site_id),
            "due": now + timedelta(days=3),
            "snap": str(snapshot_id),
        },
    )
    return {
        "seeded": seeded,
        "people": dict(seeded.people),
        "orgs": {"hq": hq, "other": other},
        "finance_grant": finance_grant,
        "other_finance_grant": other_finance_grant,
        "replen_id": replen_id,
        "now": now,
    }


def _req(
    env: dict[str, Any],
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    key: str | None = None,
    account: str = "admin",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    query = ""
    if params:
        from urllib.parse import urlencode

        query = "?" + urlencode({k: v for k, v in params.items() if v is not None})
    headers: dict[str, str] = {}
    if method == "POST":
        headers["Idempotency-Key"] = key or f"ar-{uuid.uuid4().hex}"
    return call(
        method,
        path + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _configure(
    env: dict[str, Any],
    *,
    level: int,
    min_amt: str,
    max_amt: str | None,
    currency: str,
    steps: list[dict[str, Any]],
    valid_from: datetime | None = None,
    key: str | None = None,
    account: str = "admin",
    org_code: str = "HQ",
) -> httpx.Response:
    body: dict[str, Any] = {
        "level": level,
        "min_amt": min_amt,
        "currency": currency,
        "steps": steps,
        "valid_from": (valid_from or (env["now"] - timedelta(hours=1))).isoformat(),
    }
    if max_amt is not None:
        body["max_amt"] = max_amt
    return _req(
        env,
        "POST",
        "/api/approval-routes/configure",
        body=body,
        key=key,
        account=account,
        org_code=org_code,
    )


def _linear_steps(role: str) -> list[dict[str, Any]]:
    return [
        {"step": 1, "kind": "review", "name": role, "next": [2]},
        {"step": 2, "kind": "end", "name": "完成", "next": []},
    ]


def _preview(
    env: dict[str, Any],
    *,
    subject: str,
    amount: str,
    currency: str,
    level: int,
    key: str | None = None,
    account: str = "admin",
    org_code: str = "HQ",
) -> httpx.Response:
    return _req(
        env,
        "POST",
        "/api/approval-routes/preview",
        body={
            "subject_id": str(env["people"][subject]),
            "amount": amount,
            "currency": currency,
            "level": level,
        },
        key=key,
        account=account,
        org_code=org_code,
    )


def _delegate(
    env: dict[str, Any],
    *,
    grant_id: uuid.UUID,
    delegate: str,
    valid_from: datetime,
    valid_to: datetime,
    key: str | None = None,
    account: str = "admin",
    org_code: str = "HQ",
) -> httpx.Response:
    return _req(
        env,
        "POST",
        "/api/approval-routes/delegate",
        body={
            "grant_id": str(grant_id),
            "delegate_id": str(env["people"][delegate]),
            "valid_from": valid_from.isoformat(),
            "valid_to": valid_to.isoformat(),
        },
        key=key,
        account=account,
        org_code=org_code,
    )


def test_approval_route_configure_intervals_steps_permissions_and_listing(
    route_env: dict[str, Any],
) -> None:
    seeded: Seeded = route_env["seeded"]
    env = route_env
    key = f"cfg-{uuid.uuid4().hex}"

    first = _configure(
        env, level=2, min_amt="0", max_amt="5000", currency="CNY",
        steps=_linear_steps("finance_manager"), key=key,
    )
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["state"] == "active"
    assert first_body["row_ver"] == 1

    # 幂等回放同键同载荷返回原结果；同键异载荷 409
    replay = _configure(
        env, level=2, min_amt="0", max_amt="5000", currency="CNY",
        steps=_linear_steps("finance_manager"), key=key,
    )
    assert replay.status_code == 201
    assert replay.json() == first_body
    expected_problem(
        _configure(
            env, level=2, min_amt="0", max_amt="6000", currency="CNY",
            steps=_linear_steps("finance_manager"), key=key,
        ),
        409,
        "CONFLICT",
    )

    # 重叠区间阻止配置
    overlap = expected_problem(
        _configure(
            env, level=2, min_amt="4500", max_amt="8000", currency="CNY",
            steps=_linear_steps("finance_manager"),
        ),
        422,
        "RULE_FAILED",
    )
    assert "重叠" in overlap["message"]
    # 缺口区间阻止配置（前一段上界 5000，新段从 6000 起）
    gap = expected_problem(
        _configure(
            env, level=2, min_amt="6000", max_amt="9000", currency="CNY",
            steps=_linear_steps("finance_manager"),
        ),
        422,
        "RULE_FAILED",
    )
    assert "缺口" in gap["message"]
    # 首段必须从 0 开始
    base_gap = expected_problem(
        _configure(
            env, level=2, min_amt="100", max_amt="500", currency="EUR",
            steps=_linear_steps("finance_manager"),
        ),
        422,
        "RULE_FAILED",
    )
    assert "缺口" in base_gap["message"]
    # 端点相接不重叠：继续配置 [5000,10000) 与 [10000,∞)
    contiguous = _configure(
        env, level=2, min_amt="5000", max_amt="10000", currency="CNY",
        steps=_linear_steps("finance_manager"),
    )
    assert contiguous.status_code == 201, contiguous.text
    unbounded = _configure(
        env, level=2, min_amt="10000", max_amt=None, currency="CNY",
        steps=_linear_steps("finance_manager"),
    )
    assert unbounded.status_code == 201, unbounded.text
    overlap_open = expected_problem(
        _configure(
            env, level=2, min_amt="9000", max_amt=None, currency="CNY",
            steps=_linear_steps("finance_manager"),
        ),
        422,
        "RULE_FAILED",
    )
    assert "重叠" in overlap_open["message"]

    # 步骤校验：循环依赖、引用不存在、结束节点带下一步、缺少结束节点、上界不大于下界
    cycle = expected_problem(
        _configure(
            env, level=3, min_amt="0", max_amt="1000", currency="CNY",
            steps=[
                {"step": 1, "kind": "review", "name": "a", "next": [2]},
                {"step": 2, "kind": "review", "name": "b", "next": [1]},
                {"step": 3, "kind": "end", "name": "end", "next": []},
            ],
        ),
        422,
        "RULE_FAILED",
    )
    assert "循环" in cycle["message"]
    missing_ref = expected_problem(
        _configure(
            env, level=3, min_amt="0", max_amt="1000", currency="CNY",
            steps=[
                {"step": 1, "kind": "review", "name": "a", "next": [9]},
                {"step": 2, "kind": "end", "name": "end", "next": []},
            ],
        ),
        422,
        "RULE_FAILED",
    )
    assert "不存在" in missing_ref["message"]
    bad_end = expected_problem(
        _configure(
            env, level=3, min_amt="0", max_amt="1000", currency="CNY",
            steps=[
                {"step": 1, "kind": "review", "name": "a", "next": [2]},
                {"step": 2, "kind": "end", "name": "end", "next": [1]},
            ],
        ),
        422,
        "RULE_FAILED",
    )
    assert "结束步骤" in bad_end["message"]
    no_end = expected_problem(
        _configure(
            env, level=3, min_amt="0", max_amt="1000", currency="CNY",
            steps=[{"step": 1, "kind": "review", "name": "a", "next": [1]}],
        ),
        422,
        "RULE_FAILED",
    )
    assert "循环" in no_end["message"] or "结束" in no_end["message"]
    bad_range = expected_problem(
        _configure(
            env, level=3, min_amt="1000", max_amt="1000", currency="CNY",
            steps=_linear_steps("finance_manager"),
        ),
        422,
        "RULE_FAILED",
    )
    assert "上界" in bad_range["message"]
    expected_problem(
        _configure(
            env, level=3, min_amt="0", max_amt="1000", currency="CNY",
            steps=_linear_steps("finance_manager"),
            valid_from=datetime(2026, 12, 20, 0, 0),
        ),
        422,
        "RULE_FAILED",
    )
    # 权限与列表查询
    expected_problem(
        _configure(
            env, level=5, min_amt="0", max_amt="100", currency="CNY",
            steps=_linear_steps("finance_manager"), account="viewer",
        ),
        403,
        "DENIED",
    )
    page = _req(env, "GET", "/api/approval-routes", account="viewer").json()
    assert len(page["items"]) == 3
    assert page["summary"]["route_count"] == 3
    assert page["summary"]["level_count"] == 1
    assert page["summary"]["currency_count"] == 1
    assert "本人自批" in page["summary"]["note"]
    assert {item["min_amt"] for item in page["items"]} == {"0", "5000", "10000"}
    assert all(item["digest"].startswith("sha256:") for item in page["items"])
    by_currency = _req(env, "GET", "/api/approval-routes", params={"currency": "EUR"}).json()
    assert by_currency["items"] == []
    by_level = _req(env, "GET", "/api/approval-routes", params={"level": 2}).json()
    assert len(by_level["items"]) == 3
    single = _req(
        env, "GET", "/api/approval-routes", params={"id": first_body["id"]}
    ).json()
    assert [item["id"] for item in single["items"]] == [first_body["id"]]
    expected_problem(
        _req(env, "GET", "/api/approval-routes", params={"id": str(uuid.uuid4())}),
        404,
        "NOT_VISIBLE",
    )
    # 游标分页稳定不重不漏
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        slice_page = _req(env, "GET", "/api/approval-routes", params=params).json()
        collected.extend(item["id"] for item in slice_page["items"])
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None and len(collected) == 3 and len(set(collected)) == 3
    # 组织隔离：OTHER 组织看不到 HQ 路由
    other_page = _req(
        env, "GET", "/api/approval-routes", account="admin", org_code="OTHER"
    ).json()
    assert other_page["items"] == []
    expected_problem(
        _req(env, "GET", "/api/approval-routes", account="noperm"), 403, "DENIED"
    )
    expected_problem(
        _req(env, "GET", "/api/approval-routes", params={"from_at": "2026-12-01T00:00:00"}),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _req(env, "GET", "/api/approval-routes", params={"cursor": "bad"}),
        400,
        "BAD_INPUT",
    )
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "approval-routes.configure" and row["decision"] == "allow"
    ]
    assert audits and "无重叠无缺口" in audits[0]["reason"]


def test_approval_route_preview_cross_org_self_approval_delegation_and_escalation(
    route_env: dict[str, Any],
) -> None:
    env = route_env
    seeded: Seeded = env["seeded"]
    now = env["now"]
    # 路由 A：HQ 等级 2 CNY [0,5000)
    route_a = _configure(
        env, level=2, min_amt="0", max_amt="5000", currency="CNY",
        steps=_linear_steps("finance_manager"),
    )
    assert route_a.status_code == 201, route_a.text
    route_a_id = route_a.json()["id"]
    # 路由 B：HQ 等级 3 USD [0,1000) 指派给不可用审批人角色
    route_b = _configure(
        env, level=3, min_amt="0", max_amt="1000", currency="USD",
        steps=_linear_steps("risk_reviewer"),
    )
    assert route_b.status_code == 201, route_b.text
    # 跨法人路由 C：OTHER 等级 4 CNY [0,2000)
    route_c = _configure(
        env, level=4, min_amt="0", max_amt="2000", currency="CNY",
        steps=_linear_steps("finance_manager"),
        account="admin",
        org_code="OTHER",
    )
    assert route_c.status_code == 201, route_c.text
    route_c_id = route_c.json()["id"]

    # 代理：有效期内代理人与已过期代理
    active_delegation = _delegate(
        env,
        grant_id=env["finance_grant"],
        delegate="delegate",
        valid_from=now - timedelta(hours=1),
        valid_to=now + timedelta(hours=1),
    )
    assert active_delegation.status_code == 201, active_delegation.text
    assert active_delegation.json()["state"] == "active"
    expired_delegation = _delegate(
        env,
        grant_id=env["finance_grant"],
        delegate="expired_delegate",
        valid_from=now - timedelta(days=2),
        valid_to=now - timedelta(days=1),
    )
    assert expired_delegation.status_code == 201, expired_delegation.text
    assert expired_delegation.json()["state"] == "expired"

    # 试算：申请人 planner 命中 finance_manager，含有效代理；过期代理被忽略
    preview_key = f"prev-{uuid.uuid4().hex}"
    preview_resp = _preview(
        env, subject="applicant", amount="1000", currency="CNY", level=2, key=preview_key
    )
    assert preview_resp.status_code == 202, preview_resp.text
    body = preview_resp.json()
    assert body["state"] == "queued"
    preview = body["preview"]
    assert preview["route_id"] == route_a_id
    assert preview["route_org_id"] == env["orgs"]["hq"]
    assert preview["route_level"] == 2
    assert preview["amount"] == "1000" and preview["currency"] == "CNY"
    assert preview["decision"] == "ready"
    assert preview["self_approval_blocked"] is False
    assert len(preview["chain"]) == 2
    step1 = preview["chain"][0]
    assert step1["step"] == 1 and step1["status"] == "ready"
    assert step1["role_code"] == "finance_manager"
    assignee_ids = {item["person_id"] for item in step1["assignees"]}
    assert str(env["people"]["finance"]) in assignee_ids
    delegate_assignee = next(
        item for item in step1["assignees"] if item["person_id"] == str(env["people"]["delegate"])
    )
    assert delegate_assignee["via_delegate"] is True
    assert delegate_assignee["delegation_id"] == active_delegation.json()["id"]
    assert str(env["people"]["expired_delegate"]) not in assignee_ids
    ignored = preview["ignored_delegations"]
    assert any(
        entry["delegate_id"] == str(env["people"]["expired_delegate"])
        and "代理已到期" in entry["reason"]
        for entry in ignored
    )
    assert preview["escalations"] == []
    # 幂等同键回放返回同一任务与试算；异载荷 409
    replay = _preview(
        env, subject="applicant", amount="1000", currency="CNY", level=2, key=preview_key
    )
    assert replay.status_code == 202 and replay.json() == body
    expected_problem(
        _preview(
            env, subject="applicant", amount="2000", currency="CNY", level=2, key=preview_key
        ),
        409,
        "CONFLICT",
    )
    # 金额端点：恰好等于排他上界 5000 不命中，返回无路由阻断
    expected_problem(
        _preview(env, subject="applicant", amount="5000", currency="CNY", level=2),
        422,
        "RULE_FAILED",
    )
    # 本人自批阻断：申请人为 finance 本人，自身被排除；有效代理仍可代审
    self_preview = _preview(
        env, subject="finance", amount="100", currency="CNY", level=2
    )
    assert self_preview.status_code == 202, self_preview.text
    self_body = self_preview.json()["preview"]
    assert self_body["self_approval_blocked"] is True
    self_step = self_body["chain"][0]
    self_assignees = {item["person_id"] for item in self_step["assignees"]}
    assert str(env["people"]["finance"]) not in self_assignees
    assert str(env["people"]["delegate"]) in self_assignees
    assert self_body["decision"] == "blocked_self_approval"
    assert "本人自批" in self_body["note"]

    # 审批人不可用：升级队列，不自动放行
    escalated = _preview(env, subject="applicant", amount="100", currency="USD", level=3)
    assert escalated.status_code == 202, escalated.text
    esc = escalated.json()["preview"]
    assert esc["decision"] == "escalated"
    assert esc["chain"][0]["status"] == "escalated"
    assert esc["chain"][0]["assignees"] == []
    assert len(esc["escalations"]) == 1
    assert "进入升级队列" in esc["escalations"][0]["handling"]
    assert "不自动放行" in esc["escalations"][0]["handling"]

    # 跨法人：sub 在 HQ 调用，但申请人同时拥有 OTHER 有效授权，命中 OTHER 路由
    cross = _preview(env, subject="applicant", amount="500", currency="CNY", level=4)
    assert cross.status_code == 202, cross.text
    cross_preview = cross.json()["preview"]
    assert cross_preview["route_id"] == route_c_id
    assert cross_preview["route_org_id"] == env["orgs"]["other"]
    assert cross_preview["route_org_code"] == "OTHER"
    cross_assignees = {item["person_id"] for item in cross_preview["chain"][0]["assignees"]}
    assert str(env["people"]["other_finance"]) in cross_assignees
    assert str(env["people"]["finance"]) not in cross_assignees

    # 未知申请人、无权限、缺少幂等键
    expected_problem(
        _preview(env, subject="applicant", amount="100", currency="JPY", level=2),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _req(
            env,
            "POST",
            "/api/approval-routes/preview",
            body={
                "subject_id": str(uuid.uuid4()),
                "amount": "100",
                "currency": "CNY",
                "level": 2,
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _preview(env, subject="nogrant", amount="100", currency="CNY", level=2),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _preview(env, subject="applicant", amount="100", currency="CNY", level=2, account="noperm"),
        403,
        "DENIED",
    )
    no_key = call(
        "POST",
        "/api/approval-routes/preview",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={
            "subject_id": str(env["people"]["applicant"]),
            "amount": "100",
            "currency": "CNY",
            "level": 2,
        },
    )
    expected_problem(no_key, 400, "BAD_INPUT")


def test_approval_delegation_validation_and_reroute_preserves_original_chain(
    route_env: dict[str, Any],
) -> None:
    env = route_env
    seeded: Seeded = env["seeded"]
    now = env["now"]
    route_a = _configure(
        env, level=2, min_amt="0", max_amt="5000", currency="CNY",
        steps=_linear_steps("finance_manager"),
    )
    assert route_a.status_code == 201, route_a.text
    route_a_id = route_a.json()["id"]
    route_d = _configure(
        env, level=5, min_amt="0", max_amt="1000", currency="CNY",
        steps=_linear_steps("finance_manager"),
    )
    assert route_d.status_code == 201, route_d.text
    route_d_id = route_d.json()["id"]

    # 代理授权校验
    key = f"dlg-{uuid.uuid4().hex}"
    created = _delegate(
        env,
        grant_id=env["finance_grant"],
        delegate="delegate",
        valid_from=now - timedelta(hours=1),
        valid_to=now + timedelta(hours=2),
        key=key,
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    replay = _delegate(
        env,
        grant_id=env["finance_grant"],
        delegate="delegate",
        valid_from=now - timedelta(hours=1),
        valid_to=now + timedelta(hours=2),
        key=key,
    )
    assert replay.status_code == 201 and replay.json() == created_body
    expected_problem(
        _delegate(
            env,
            grant_id=env["finance_grant"],
            delegate="expired_delegate",
            valid_from=now - timedelta(hours=1),
            valid_to=now + timedelta(hours=2),
            key=key,
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _delegate(
            env,
            grant_id=env["finance_grant"],
            delegate="delegate",
            valid_from=now - timedelta(hours=1),
            valid_to=now + timedelta(hours=2),
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _delegate(
            env,
            grant_id=env["finance_grant"],
            delegate="delegate",
            valid_from=now + timedelta(hours=2),
            valid_to=now + timedelta(hours=1),
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _delegate(
            env,
            grant_id=env["finance_grant"],
            delegate="finance",
            valid_from=now,
            valid_to=now + timedelta(hours=1),
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _delegate(
            env,
            grant_id=env["finance_grant"],
            delegate="delegate",
            valid_from=now,
            valid_to=now + timedelta(hours=1),
            account="viewer",
        ),
        403,
        "DENIED",
    )
    expected_problem(
        _delegate(
            env,
            grant_id=uuid.uuid4(),
            delegate="delegate",
            valid_from=now,
            valid_to=now + timedelta(hours=1),
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _delegate(
            env,
            grant_id=env["finance_grant"],
            delegate="other_finance",
            valid_from=datetime(2026, 12, 20, 0, 0),
            valid_to=datetime(2026, 12, 21, 0, 0),
        ),
        422,
        "RULE_FAILED",
    )
    scheduled = _delegate(
        env,
        grant_id=env["finance_grant"],
        delegate="other_finance",
        valid_from=now + timedelta(hours=2),
        valid_to=now + timedelta(hours=3),
    )
    assert scheduled.status_code == 201 and scheduled.json()["state"] == "scheduled"

    # 在途审批实例（原链）与改签目标路由
    approval_id = uuid.uuid4()
    old_chain = {
        "steps": [
            {
                "step": 1,
                "name": "finance_manager",
                "kind": "review",
                "assignees": [
                    {
                        "person_id": str(env["people"]["finance"]),
                        "identity_key": "finance",
                        "via_delegate": False,
                    }
                ],
                "status": "ready",
            }
        ],
        "decision": "ready",
    }
    expires_at = now + timedelta(days=1)
    _run(
        seeded,
        """
        INSERT INTO decide.approval
          (tenant_id, id, replen_id, route_id, applicant_id, digest, chain, state, expires_at)
        VALUES (:t, :id, :replen, :route, :applicant, 'old-approval-digest',
                CAST(:chain AS jsonb), 'pending', :expires_at)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(approval_id),
            "replen": str(env["replen_id"]),
            "route": route_a_id,
            "applicant": str(env["people"]["applicant"]),
            "chain": json.dumps(old_chain, ensure_ascii=False),
            "expires_at": expires_at,
        },
    )
    # 版本冲突 / 其他组织 / 权限
    expected_problem(
        _req(
            env,
            "POST",
            "/api/approval-routes/reroute",
            body={
                "id": route_d_id,
                "expected_version": 99,
                "approval_id": str(approval_id),
                "reason": "版本冲突",
            },
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _req(
            env,
            "POST",
            "/api/approval-routes/reroute",
            body={
                "id": route_d_id,
                "expected_version": 1,
                "approval_id": str(approval_id),
                "reason": "越权",
            },
            account="viewer",
        ),
        403,
        "DENIED",
    )
    expected_problem(
        _req(
            env,
            "POST",
            "/api/approval-routes/reroute",
            body={
                "id": route_d_id,
                "expected_version": 1,
                "approval_id": str(uuid.uuid4()),
                "reason": "不存在审批",
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    # 改签成功
    reroute_key = f"reroute-{uuid.uuid4().hex}"
    reroute_body = {
        "id": route_d_id,
        "expected_version": 1,
        "approval_id": str(approval_id),
        "reason": "补充风控复核路径",
    }
    reroute = _req(
        env, "POST", "/api/approval-routes/reroute", body=reroute_body, key=reroute_key
    )
    assert reroute.status_code == 202, reroute.text
    reroute_data = reroute.json()
    new_approval_id = reroute_data["approval_id"]
    assert new_approval_id != str(approval_id)
    assert reroute_data["route_id"] == route_d_id
    job = call(
        "GET",
        f"/api/jobs/{reroute_data['job_id']}",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200 and job.json()["state"] == "succeeded"
    assert job.json()["result_ids"] == [new_approval_id]

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        old_row = conn.execute(
            text(
                "SELECT state, chain, route_id, digest, replen_id FROM decide.approval "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(approval_id)},
        ).mappings().one()
        new_row = conn.execute(
            text(
                "SELECT state, chain, route_id, applicant_id, replen_id, digest, expires_at "
                "FROM decide.approval WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": new_approval_id},
        ).mappings().one()
    old_chain_after = (
        old_row["chain"] if isinstance(old_row["chain"], dict) else json.loads(old_row["chain"])
    )
    assert old_row["state"] == "void"
    assert old_chain_after == old_chain
    assert old_row["digest"] == "old-approval-digest"
    assert str(old_row["route_id"]) == route_a_id
    new_chain = new_row["chain"] if isinstance(new_row["chain"], dict) else json.loads(new_row["chain"])
    assert new_row["state"] == "pending"
    assert str(new_row["route_id"]) == route_d_id
    assert str(new_row["applicant_id"]) == str(env["people"]["applicant"])
    assert str(new_row["replen_id"]) == str(env["replen_id"])
    assert new_row["digest"] != old_row["digest"]
    assert new_chain["original_chain"] == old_chain
    assert new_chain["original_approval_id"] == str(approval_id)
    assert new_chain["original_route_id"] == route_a_id
    assert len(new_chain["reauthorizations"]) == 1
    reauth = new_chain["reauthorizations"][0]
    assert reauth["reason"] == "补充风控复核路径"
    assert reauth["from_approval_id"] == str(approval_id)
    assert reauth["to_approval_id"] == new_approval_id
    assert reauth["from_route_id"] == route_a_id
    assert reauth["to_route_id"] == route_d_id
    assert reauth["previous_chain"] == old_chain
    assert new_chain["steps"][0]["name"] == "finance_manager"
    # 幂等回放；同键异载荷 409；已 void 的原实例不能重复改签
    replay = _req(
        env, "POST", "/api/approval-routes/reroute", body=reroute_body, key=reroute_key
    )
    assert replay.status_code == 202 and replay.json() == reroute_data
    expected_problem(
        _req(
            env,
            "POST",
            "/api/approval-routes/reroute",
            body={**reroute_body, "reason": "不同载荷"},
            key=reroute_key,
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _req(
            env,
            "POST",
            "/api/approval-routes/reroute",
            body={
                "id": route_d_id,
                "expected_version": 1,
                "approval_id": str(approval_id),
                "reason": "已作废实例再次改签",
            },
        ),
        409,
        "CONFLICT",
    )
    # GET 页面可见审批实例与代理状态
    page = _req(env, "GET", "/api/approval-routes", account="viewer").json()
    approvals = {entry["id"]: entry for entry in page["approvals"]}
    assert approvals[str(approval_id)]["state"] == "void"
    assert approvals[new_approval_id]["state"] == "pending"
    assert approvals[new_approval_id]["chain"]["reauthorizations"][0]["reason"] == "补充风控复核路径"
    delegation_states = {entry["id"]: entry["state"] for entry in page["delegations"]}
    assert delegation_states[created_body["id"]] == "active"
    assert delegation_states[scheduled.json()["id"]] == "scheduled"
    assert page["summary"]["approval_count"] == 2
    assert page["summary"]["delegation_count"] >= 2
    assert {grant["role_code"] for grant in page["grants"]} >= {"finance_manager"}
    assert any(person["id"] == str(env["people"]["applicant"]) for person in page["persons"])
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "approval-routes.reroute" and row["decision"] == "allow"
    ]
    assert audits and "保留原链" in audits[0]["reason"]
