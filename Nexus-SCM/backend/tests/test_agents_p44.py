"""P44 AI 中心 / 智能体管理测试。

覆盖：智能体目录职责/责任组织/允许工具、运行成功数/失败率/调用费用趋势；
手动运行只处理有权限对象、费用熔断、暂停后拒绝新运行；暂停后定时触发不再创建任务，
在途运行与历史记录保留；字段权限脱敏、组织隔离、幂等与错误校验。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.modules.gov.agents import scheduled_trigger
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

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
    seeded: Seeded,
    org_code: str,
    cutoff: datetime,
    ready_batch: uuid.UUID,
    *,
    sealed: bool,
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
            "manifest": f"manifest-agents-{snapshot_id.hex[:6]}",
            "archive": f"archive-agents-{snapshot_id.hex[:6]}",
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
def agent_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in (
        "operator",
        "viewer",
        "limited_viewer",
        "noperm",
        "other_operator",
        "service_identity",
        "no_perm_identity",
        "other_identity",
    ):
        seeded.create_person(person)
    seeded.grant(
        "operator",
        "HQ",
        "agent_operator",
        ["agents.read", "agents.run", "agents.pause"],
        ["*"],
    )
    seeded.grant("viewer", "HQ", "agent_viewer", ["agents.read"], ["*"])
    seeded.grant("limited_viewer", "HQ", "agent_qty_viewer", ["agents.read"], ["quantity"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_operator",
        "OTHER",
        "other_agent_operator",
        ["agents.read", "agents.run", "agents.pause"],
        ["*"],
    )
    seeded.grant("service_identity", "HQ", "service_reader", ["inventory.read", "tasks.read"], ["*"])
    seeded.grant("no_perm_identity", "HQ", "service_minimal", ["session.read"], ["*"])
    seeded.grant("other_identity", "OTHER", "service_other", ["session.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    now = datetime.now(UTC)
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'agents-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-agents', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=True)
    unsealed_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=False)
    other_snapshot_id = _make_snapshot(seeded, "OTHER", cutoff, batch_id, sealed=True)
    # 库存数据供授权只读工具汇总
    material_id = uuid.uuid4()
    site_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
        VALUES (:t, :id, 'AGENT-MAT-1', 'EA', 'chip', :vf)
        """,
        {"t": t, "id": str(material_id), "vf": datetime(2025, 1, 1, tzinfo=UTC)},
    )
    _run(
        seeded,
        """
        INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
        VALUES (:t, :id, :org, 'WH-AGENT', 'WH', 'Asia/Shanghai', 'D')
        """,
        {"t": t, "id": str(site_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO logi.stock
          (tenant_id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
        VALUES (:t, :site, :mat, 'A1', 'L1', 120, 10, 20, 1)
        """,
        {"t": t, "site": str(site_id), "mat": str(material_id)},
    )

    def insert_agent(
        *,
        name: str,
        identity_id: uuid.UUID,
        org_code: str,
        state: str,
        duty: str,
        allowed_tools: list[str],
        budget: str = "1.0",
        extra: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        agent_id = uuid.uuid4()
        cfg: dict[str, Any] = {
            "org_id": str(seeded.orgs[org_code]),
            "state": state,
            "duty": duty,
            "allowed_tools": allowed_tools,
            "schedule": "0 6 * * *",
            "zone": "Asia/Shanghai",
        }
        if extra:
            cfg.update(extra)
        import json

        _run(
            seeded,
            """
            INSERT INTO ai.agent
              (tenant_id, id, identity_id, name, rev, trigger_rule, budget, currency)
            VALUES (:t, :id, :identity, :name, 1, CAST(:rule AS jsonb), :budget, 'CNY')
            """,
            {
                "t": t,
                "id": str(agent_id),
                "identity": str(identity_id),
                "name": name,
                "rule": json.dumps(cfg, ensure_ascii=False),
                "budget": budget,
            },
        )
        return agent_id

    active_id = insert_agent(
        name="缺料分析智能体",
        identity_id=seeded.people["service_identity"],
        org_code="HQ",
        state="active",
        duty="每日检查库存覆盖并识别缺料风险",
        allowed_tools=["inventory_overview", "task_overview"],
    )
    paused_id = insert_agent(
        name="订单延期巡检智能体",
        identity_id=seeded.people["service_identity"],
        org_code="HQ",
        state="paused",
        duty="巡检采购与订单履约延期风险",
        allowed_tools=["task_overview"],
        budget="0.5",
        extra={
            "paused_at": "2026-12-18T08:00:00+00:00",
            "pause_reason": "模型输出待复核，人工暂停",
        },
    )
    limited_identity_id = insert_agent(
        name="受限身份智能体",
        identity_id=seeded.people["no_perm_identity"],
        org_code="HQ",
        state="active",
        duty="核对无授权对象的运行边界",
        allowed_tools=["inventory_overview"],
    )
    zero_budget_id = insert_agent(
        name="零预算智能体",
        identity_id=seeded.people["service_identity"],
        org_code="HQ",
        state="active",
        duty="零预算熔断验证",
        allowed_tools=["inventory_overview"],
        budget="0",
    )
    other_id = insert_agent(
        name="华北巡检智能体",
        identity_id=seeded.people["other_identity"],
        org_code="OTHER",
        state="active",
        duty="华北区域巡检",
        allowed_tools=["task_overview"],
    )
    run_specs = [
        (uuid.uuid4(), "ok", "0.1", 100, datetime(2026, 12, 17, 2, tzinfo=UTC), "运行成功 1"),
        (uuid.uuid4(), "failed", "0.2", 200, datetime(2026, 12, 18, 2, tzinfo=UTC), None),
        (uuid.uuid4(), "ok", "0.3", 300, datetime(2026, 12, 19, 2, tzinfo=UTC), "运行成功 2"),
    ]
    for run_id, outcome, cost, tokens, created_at, answer in run_specs:
        _run(
            seeded,
            """
            INSERT INTO ai.run
              (tenant_id, id, created_at, agent_id, actor_id, snapshot_id, model, config_hash,
               cost, currency, tokens, outcome, answer)
            VALUES (:t, :id, :created_at, :agent, :actor, :snap, 'mock/nexus-1', 'cfg-hash',
                    :cost, 'CNY', :tokens, :outcome, :answer)
            """,
            {
                "t": t,
                "id": str(run_id),
                "created_at": created_at,
                "agent": str(active_id),
                "actor": str(seeded.people["service_identity"]),
                "snap": str(snapshot_id),
                "cost": cost,
                "tokens": tokens,
                "outcome": outcome,
                "answer": answer,
            },
        )
    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "cutoff": cutoff,
        "now": now,
        "active_id": active_id,
        "paused_id": paused_id,
        "limited_id": limited_identity_id,
        "zero_budget_id": zero_budget_id,
        "other_id": other_id,
        "run_ids": [spec[0] for spec in run_specs],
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
        query = "?" + "&".join(
            f"{key}={value}" for key, value in params.items() if value is not None
        )
    return call(
        "GET",
        "/api/agents" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    account: str = "operator",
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


def _agent_item(env: dict[str, Any], agent_id: uuid.UUID, *, account: str = "viewer") -> dict[str, Any]:
    response = _get(env, account=account, params={"id": str(agent_id)})
    assert response.status_code == 200, response.text
    return response.json()["items"][0]


def _run_count(env: dict[str, Any], agent_id: uuid.UUID) -> int:
    seeded: Seeded = env["seeded"]
    return int(
        _run(
            seeded,
            "SELECT count(*) FROM ai.run WHERE tenant_id = :t AND agent_id = :a",
            {"t": str(seeded.tenant_id), "a": str(agent_id)},
        )
    )


def test_agent_catalog_stats_filters_org_and_redaction(agent_env: dict[str, Any]) -> None:
    response = _get(agent_env, params={"snapshot_id": str(agent_env["snapshot_id"])})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["snapshot_id"] == str(agent_env["snapshot_id"])
    assert body["redacted"] == []
    items = {item["id"]: item for item in body["items"]}
    assert str(agent_env["other_id"]) not in items
    active = items[str(agent_env["active_id"])]
    assert active["state"] == "active"
    assert active["responsibility"] == "每日检查库存覆盖并识别缺料风险"
    assert active["org_id"] == str(agent_env["seeded"].orgs["HQ"])
    assert active["identity_id"] == str(agent_env["seeded"].people["service_identity"])
    assert active["allowed_tools"] == ["inventory_overview", "task_overview"]
    assert active["budget"] == "1"
    assert active["currency"] == "CNY"
    assert active["run_count"] == 3
    assert active["success_count"] == 2
    assert active["failed_count"] == 1
    assert active["failure_rate"] == "0.333333"
    assert active["total_cost"] == "0.6"
    assert active["total_tokens"] == 600
    assert active["last_run_id"] == str(agent_env["run_ids"][2])
    assert active["last_success_at"] == "2026-12-19T02:00:00+00:00"
    assert [run["outcome"] for run in active["recent_runs"]] == ["ok", "failed", "ok"]
    assert active["recent_runs"][0]["cost"] == "0.3"
    assert active["digest"].startswith("sha256:")

    paused = items[str(agent_env["paused_id"])]
    assert paused["state"] == "paused"
    assert paused["run_count"] == 0
    assert paused["failure_rate"] == "0"
    assert paused["pause_reason"] == "模型输出待复核，人工暂停"
    assert paused["paused_at"] == "2026-12-18T08:00:00+00:00"
    assert "last_run_id" not in paused
    assert "last_success_at" not in paused

    # 筛选：状态、关键字、分页、id 与组织隔离
    active_only = _get(agent_env, params={"state": "active"})
    active_ids = {item["id"] for item in active_only.json()["items"]}
    assert str(agent_env["active_id"]) in active_ids
    assert str(agent_env["paused_id"]) not in active_ids
    paused_only = _get(agent_env, params={"state": "paused"})
    assert [item["id"] for item in paused_only.json()["items"]] == [str(agent_env["paused_id"])]
    keyword = _get(agent_env, params={"keyword": "缺料"})
    assert [item["id"] for item in keyword.json()["items"]] == [str(agent_env["active_id"])]
    keyword2 = _get(agent_env, params={"keyword": "巡检"})
    assert [item["id"] for item in keyword2.json()["items"]] == [str(agent_env["paused_id"])]
    page1 = _get(agent_env, params={"limit": 2})
    assert len(page1.json()["items"]) == 2
    assert page1.json()["next_cursor"]
    page2 = _get(agent_env, params={"limit": 2, "cursor": page1.json()["next_cursor"]})
    assert len(page2.json()["items"]) == 2
    assert "next_cursor" not in page2.json()
    other = _get(agent_env, account="other_operator", org_code="OTHER")
    assert [item["id"] for item in other.json()["items"]] == [str(agent_env["other_id"])]

    # 无费用字段权：金额与预算脱敏，不泄露费用
    limited = _get(agent_env, account="limited_viewer", params={"id": str(agent_env["active_id"])})
    assert limited.status_code == 200, limited.text
    lbody = limited.json()
    assert set(lbody["redacted"]) == {"cost", "budget"}
    litem = lbody["items"][0]
    assert "budget" not in litem
    assert "total_cost" not in litem
    assert "currency" not in litem
    assert all("cost" not in run for run in litem["recent_runs"])
    assert "0.6" not in limited.text

    expected_problem(_get(agent_env, account="noperm"), 403, "DENIED")
    expected_problem(_get(agent_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(_get(agent_env, params={"state": "unknown"}), 400, "BAD_INPUT")
    expected_problem(
        _get(agent_env, params={"snapshot_id": str(agent_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(agent_env, params={"snapshot_id": str(agent_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _get(agent_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            agent_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )


def test_manual_run_scope_budget_idempotency_and_failure_trend(agent_env: dict[str, Any]) -> None:
    seeded: Seeded = agent_env["seeded"]
    active_id = agent_env["active_id"]
    active_before = _agent_item(agent_env, active_id)
    runs_before = _run_count(agent_env, active_id)

    # 无权限、版本冲突、暂停智能体、未封存/跨组织快照均拒绝
    expected_problem(
        _post(
            agent_env,
            "/api/agents/run",
            {
                "id": str(active_id),
                "expected_version": active_before["row_ver"],
                "snapshot_id": str(agent_env["snapshot_id"]),
            },
            account="viewer",
        ),
        403,
        "DENIED",
    )
    expected_problem(
        _post(
            agent_env,
            "/api/agents/run",
            {
                "id": str(active_id),
                "expected_version": active_before["row_ver"] + 5,
                "snapshot_id": str(agent_env["snapshot_id"]),
            },
        ),
        409,
        "CONFLICT",
    )
    paused = _agent_item(agent_env, agent_env["paused_id"])
    paused_run = _post(
        agent_env,
        "/api/agents/run",
        {
            "id": str(agent_env["paused_id"]),
            "expected_version": paused["row_ver"],
            "snapshot_id": str(agent_env["snapshot_id"]),
        },
    )
    expected_problem(paused_run, 409, "CONFLICT")
    expected_problem(
        _post(
            agent_env,
            "/api/agents/run",
            {
                "id": str(active_id),
                "expected_version": active_before["row_ver"],
                "snapshot_id": str(agent_env["unsealed_snapshot_id"]),
            },
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            agent_env,
            "/api/agents/run",
            {
                "id": str(active_id),
                "expected_version": active_before["row_ver"],
                "snapshot_id": str(agent_env["other_snapshot_id"]),
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            agent_env,
            "/api/agents/run",
            {
                "id": str(agent_env["other_id"]),
                "expected_version": 1,
                "snapshot_id": str(agent_env["snapshot_id"]),
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    no_key = call(
        "POST",
        "/api/agents/run",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={
            "id": str(active_id),
            "expected_version": active_before["row_ver"],
            "snapshot_id": str(agent_env["snapshot_id"]),
        },
    )
    expected_problem(no_key, 400, "BAD_INPUT")
    assert _run_count(agent_env, active_id) == runs_before

    # 正常手动运行：只调用授权只读工具，幂等同键回放不重复产生运行
    key = f"run-{uuid.uuid4().hex}"
    payload = {
        "id": str(active_id),
        "expected_version": active_before["row_ver"],
        "snapshot_id": str(agent_env["snapshot_id"]),
    }
    first = _post(agent_env, "/api/agents/run", payload, key=key)
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]
    replay = _post(agent_env, "/api/agents/run", payload, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    changed = _post(
        agent_env,
        "/api/agents/run",
        {**payload, "snapshot_id": str(agent_env["unsealed_snapshot_id"])},
        key=key,
    )
    expected_problem(changed, 409, "CONFLICT")
    assert _run_count(agent_env, active_id) == runs_before + 1
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        job = conn.execute(
            text("SELECT state, result_key FROM gov.job WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": job_id},
        ).one()
        assert job[0] == "succeeded"
        run_row = conn.execute(
            text(
                """
                SELECT id, agent_id, actor_id, snapshot_id, model, outcome, cost, tokens, answer
                FROM ai.run
                WHERE tenant_id = :t AND agent_id = :a
                ORDER BY created_at DESC, id DESC LIMIT 1
                """
            ),
            {"t": str(seeded.tenant_id), "a": str(active_id)},
        ).mappings().one()
        assert run_row["actor_id"] == seeded.people["service_identity"]
        assert run_row["snapshot_id"] == agent_env["snapshot_id"]
        assert run_row["model"] == "mock/nexus-1"
        assert run_row["outcome"] == "ok"
        assert str(run_row["cost"]) in ("0.04", "0.040000")
        assert run_row["tokens"] == 67
        assert "inventory_overview" in (run_row["answer"] or "")
        tool_rows = conn.execute(
            text(
                "SELECT tool, outcome, approval_id FROM ai.tool_call "
                "WHERE tenant_id = :t AND run_id = :run"
            ),
            {"t": str(seeded.tenant_id), "run": run_row["id"]},
        ).all()
        assert len(tool_rows) == 1
        assert tool_rows[0][0] == "inventory_overview"
        assert tool_rows[0][1] == "ok"
        assert tool_rows[0][2] is None
        audit = conn.execute(
            text(
                "SELECT count(*) FROM gov.audit WHERE tenant_id = :t AND operation = 'agents.run' "
                "AND object_key = :key"
            ),
            {"t": str(seeded.tenant_id), "key": f"agent:{active_id}"},
        ).scalar_one()
        assert audit >= 1
    after_run = _agent_item(agent_env, active_id)
    assert after_run["run_count"] == runs_before + 1
    assert after_run["success_count"] == 3
    assert after_run["failed_count"] == 1
    assert after_run["total_cost"] == "0.64"
    assert after_run["total_tokens"] == 667
    assert after_run["last_run_id"] == str(run_row["id"])
    assert after_run["recent_runs"][0]["id"] == str(run_row["id"])
    assert after_run["recent_runs"][0]["outcome"] == "ok"

    # 受限身份：无可授权工具时只返回原单入口，不调用任何工具、不泄露库存数据
    limited = _agent_item(agent_env, agent_env["limited_id"])
    limited_before = _run_count(agent_env, agent_env["limited_id"])
    limited_run = _post(
        agent_env,
        "/api/agents/run",
        {
            "id": str(agent_env["limited_id"]),
            "expected_version": limited["row_ver"],
            "snapshot_id": str(agent_env["snapshot_id"]),
        },
    )
    assert limited_run.status_code == 202, limited_run.text
    limited_after = _agent_item(agent_env, agent_env["limited_id"])
    assert _run_count(agent_env, agent_env["limited_id"]) == limited_before + 1
    assert limited_after["success_count"] == 1
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        limited_row = conn.execute(
            text(
                "SELECT id, outcome, answer FROM ai.run WHERE tenant_id = :t AND agent_id = :a "
                "ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"t": str(seeded.tenant_id), "a": str(agent_env["limited_id"])},
        ).mappings().one()
        assert limited_row["outcome"] == "ok"
        assert "没有可用授权工具" in (limited_row["answer"] or "")
        assert "120" not in (limited_row["answer"] or "")
        tool_count = conn.execute(
            text(
                "SELECT count(*) FROM ai.tool_call WHERE tenant_id = :t AND run_id = :run"
            ),
            {"t": str(seeded.tenant_id), "run": limited_row["id"]},
        ).scalar_one()
        assert tool_count == 0

    # 零预算：费用熔断不调用模型，记录失败趋势
    zero = _agent_item(agent_env, agent_env["zero_budget_id"])
    zero_run = _post(
        agent_env,
        "/api/agents/run",
        {
            "id": str(agent_env["zero_budget_id"]),
            "expected_version": zero["row_ver"],
            "snapshot_id": str(agent_env["snapshot_id"]),
        },
    )
    assert zero_run.status_code == 202, zero_run.text
    zero_job_id = zero_run.json()["job_id"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        assert conn.execute(
            text("SELECT state FROM gov.job WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": zero_job_id},
        ).scalar_one() == "failed"
        zero_outcome = conn.execute(
            text(
                "SELECT outcome FROM ai.run WHERE tenant_id = :t AND agent_id = :a "
                "ORDER BY created_at DESC, id DESC LIMIT 1"
            ),
            {"t": str(seeded.tenant_id), "a": str(agent_env["zero_budget_id"])},
        ).scalar_one()
        assert zero_outcome == "budget_exceeded"
    zero_after = _agent_item(agent_env, agent_env["zero_budget_id"])
    assert zero_after["run_count"] == 1
    assert zero_after["failed_count"] == 1
    assert zero_after["success_count"] == 0
    assert zero_after["failure_rate"] == "1"


def test_pause_stops_scheduled_trigger_and_preserves_inflight(agent_env: dict[str, Any]) -> None:
    seeded: Seeded = agent_env["seeded"]
    active_id = agent_env["active_id"]
    active = _agent_item(agent_env, active_id)

    # 活跃时定时触发可创建排队任务，同槽位去重
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            started = scheduled_trigger(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                agent_id=active_id,
                snapshot_id=agent_env["snapshot_id"],
                slot="2026-12-20T06:00",
                actor_id=seeded.people["operator"],
            )
            assert started["started"] is True
            assert started["job_id"]
            duplicate = scheduled_trigger(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                agent_id=active_id,
                snapshot_id=agent_env["snapshot_id"],
                slot="2026-12-20T06:00",
                actor_id=seeded.people["operator"],
            )
            assert duplicate["started"] is False
            assert duplicate["reason"] == "duplicate_slot"
            assert duplicate["job_id"] == started["job_id"]
            session.flush()
        finally:
            session.close()

    # 模拟在途运行（执行中）+ 已发动作记录，暂停后必须保留
    inflight_run = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO ai.run
          (tenant_id, id, agent_id, actor_id, snapshot_id, model, config_hash,
           cost, currency, tokens, outcome, answer)
        VALUES (:t, :id, :agent, :actor, :snap, 'mock/nexus-1', 'inflight-cfg',
                0, 'CNY', 0, 'running', NULL)
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(inflight_run),
            "agent": str(active_id),
            "actor": str(seeded.people["service_identity"]),
            "snap": str(agent_env["snapshot_id"]),
        },
    )
    outbox_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.outbox (tenant_id, id, topic, event_key, payload, attempts, available_at)
        VALUES (:t, :id, 'actions.dispatched', 'p44-inflight-action', '{}', 0, :at)
        """,
        {"t": str(seeded.tenant_id), "id": str(outbox_id), "at": datetime.now(UTC)},
    )
    run_before = _run_count(agent_env, active_id)
    job_before = int(
        _run(
            seeded,
            "SELECT count(*) FROM gov.job WHERE tenant_id = :t AND kind = 'agents.scheduled'",
            {"t": str(seeded.tenant_id)},
        )
    )

    # 版本冲突与重复暂停
    expected_problem(
        _post(
            agent_env,
            "/api/agents/pause",
            {
                "id": str(active_id),
                "expected_version": active["row_ver"] + 4,
                "reason": "版本冲突",
            },
        ),
        409,
        "CONFLICT",
    )
    paused_existing = _agent_item(agent_env, agent_env["paused_id"])
    expected_problem(
        _post(
            agent_env,
            "/api/agents/pause",
            {
                "id": str(agent_env["paused_id"]),
                "expected_version": paused_existing["row_ver"],
                "reason": "重复暂停",
            },
        ),
        409,
        "CONFLICT",
    )
    no_perm = _post(
        agent_env,
        "/api/agents/pause",
        {"id": str(active_id), "expected_version": active["row_ver"], "reason": "无权限"},
        account="viewer",
    )
    expected_problem(no_perm, 403, "DENIED")

    paused = _post(
        agent_env,
        "/api/agents/pause",
        {
            "id": str(active_id),
            "expected_version": active["row_ver"],
            "reason": "模型输出待复核，人工暂停",
        },
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["state"] == "paused"
    assert paused.json()["row_ver"] == active["row_ver"] + 1
    after = _agent_item(agent_env, active_id)
    assert after["state"] == "paused"
    assert after["pause_reason"] == "模型输出待复核，人工暂停"
    assert after["paused_at"] is not None
    # 历史运行统计与在途运行保留
    assert after["run_count"] == active["run_count"] + 1
    assert after["success_count"] == active["success_count"]
    assert after["total_cost"] == active["total_cost"]
    assert any(run["id"] == str(inflight_run) and run["outcome"] == "running" for run in after["recent_runs"])

    # 停用后手动运行拒绝，不新增运行或任务
    after_run = _post(
        agent_env,
        "/api/agents/run",
        {
            "id": str(active_id),
            "expected_version": after["row_ver"],
            "snapshot_id": str(agent_env["snapshot_id"]),
        },
    )
    expected_problem(after_run, 409, "CONFLICT")
    assert _run_count(agent_env, active_id) == run_before

    # 停用后下一轮定时触发不再启动新任务
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            skipped = scheduled_trigger(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                agent_id=active_id,
                snapshot_id=agent_env["snapshot_id"],
                slot="2026-12-21T06:00",
                actor_id=seeded.people["operator"],
            )
            assert skipped["started"] is False
            assert skipped["reason"] == "agent_paused"
            assert skipped["job_id"] is None
            session.flush()
        finally:
            session.close()
    job_after = int(
        _run(
            seeded,
            "SELECT count(*) FROM gov.job WHERE tenant_id = :t AND kind = 'agents.scheduled'",
            {"t": str(seeded.tenant_id)},
        )
    )
    assert job_after == job_before
    # 在途运行动作记录保留
    assert _run(
        seeded,
        "SELECT count(*) FROM ai.run WHERE tenant_id = :t AND id = :id AND outcome = 'running'",
        {"t": str(seeded.tenant_id), "id": str(inflight_run)},
    ) == 1
    assert _run(
        seeded,
        "SELECT count(*) FROM gov.outbox WHERE tenant_id = :t AND id = :id",
        {"t": str(seeded.tenant_id), "id": str(outbox_id)},
    ) == 1
    audit = _run(
        seeded,
        "SELECT count(*) FROM gov.audit WHERE tenant_id = :t AND operation = 'agents.pause' "
        "AND object_key = :key",
        {"t": str(seeded.tenant_id), "key": f"agent:{active_id}"},
    )
    assert audit >= 1
