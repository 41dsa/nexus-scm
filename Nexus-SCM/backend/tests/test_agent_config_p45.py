"""P45 智能体配置测试。

覆盖：草稿保存与幂等/版本冲突、工具权限不得超过服务身份并显示缺项、时区/周期预览
下一次触发时间、成本与输出/超时上限保存、评测通过后发布绑定新运行配置、回退配置保留
在途运行原配置记录、组织隔离与查询分页。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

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
            "manifest": f"manifest-ac-{snapshot_id.hex[:6]}",
            "archive": f"archive-ac-{snapshot_id.hex[:6]}",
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
def config_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in (
        "platform",
        "service_full",
        "service_limited",
        "service_none",
        "noperm",
        "other_platform",
        "other_service",
    ):
        seeded.create_person(person)
    seeded.grant(
        "platform",
        "HQ",
        "agent_config_admin",
        [
            "agent-config.read",
            "agent-config.save",
            "agent-config.publish",
            "agent-config.rollback",
            "agents.read",
            "agents.run",
            "jobs.read",
        ],
        ["*"],
    )
    seeded.grant(
        "service_full",
        "HQ",
        "service_runner",
        ["inventory.read", "tasks.read", "risks.read", "tracking.read"],
        ["*"],
    )
    seeded.grant("service_limited", "HQ", "service_reader", ["inventory.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_platform",
        "OTHER",
        "other_agent_config_admin",
        ["agent-config.read", "agent-config.save", "agent-config.publish", "agent-config.rollback"],
        ["*"],
    )
    seeded.grant("other_service", "OTHER", "other_service_runner", ["inventory.read"], ["*"])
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
        VALUES (:t, :id, :org, 'ERP', 'ac-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-ac', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    sealed_snapshot = _make_snapshot(
        seeded, "HQ", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )
    other_snapshot = _make_snapshot(
        seeded, "OTHER", datetime(2026, 12, 20, 12, 0, tzinfo=UTC), batch_id, sealed=True
    )

    def insert_evaluation(
        org_code: str, snapshot: uuid.UUID, model: str, test_set: str, *, passed: bool
    ) -> uuid.UUID:
        evaluation_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO ai.evaluation
              (tenant_id, id, snapshot_id, model, test_set, scores, passed)
            VALUES (:t, :id, :snap, :model, :test_set, CAST(:scores AS jsonb), :passed)
            """,
            {
                "t": t,
                "id": str(evaluation_id),
                "snap": str(snapshot),
                "model": model,
                "test_set": test_set,
                "scores": json.dumps({"recall": 0.95, "unauthorized_outputs": 0}),
                "passed": passed,
            },
        )
        return evaluation_id

    eval_passed = insert_evaluation("HQ", sealed_snapshot, "mock/nexus-1", "agent-config-v1", passed=True)
    eval_failed = insert_evaluation("HQ", sealed_snapshot, "mock/nexus-1", "agent-config-fail", passed=False)
    eval_other = insert_evaluation("OTHER", other_snapshot, "mock/nexus-1", "other-v1", passed=True)

    def insert_agent(
        org_code: str,
        identity_key: str,
        name: str,
        *,
        tools: list[str] | None = None,
        budget: str = "1.0",
    ) -> uuid.UUID:
        agent_id = uuid.uuid4()
        trigger_rule = {
            "org_id": str(seeded.orgs[org_code]),
            "state": "active",
            "duty": "每日巡检授权范围风险",
            "allowed_tools": tools or ["inventory_overview", "task_overview"],
            "schedule": "0 6 * * *",
            "zone": "Asia/Shanghai",
            "max_outputs": 10,
            "timeout_seconds": 30,
        }
        _run(
            seeded,
            """
            INSERT INTO ai.agent
              (tenant_id, id, identity_id, name, rev, trigger_rule, budget, currency)
            VALUES (:t, :id, :identity, :name, 1, CAST(:tr AS jsonb),
                    CAST(:budget AS numeric), 'CNY')
            """,
            {
                "t": t,
                "id": str(agent_id),
                "identity": str(seeded.people[identity_key]),
                "name": name,
                "tr": json.dumps(trigger_rule, ensure_ascii=False),
                "budget": budget,
            },
        )
        return agent_id

    agent_id = insert_agent("HQ", "service_full", "配置演示智能体")
    other_agent = insert_agent("OTHER", "other_service", "其他组织智能体")
    return {
        "seeded": seeded,
        "agent_id": agent_id,
        "other_agent": other_agent,
        "sealed_snapshot": sealed_snapshot,
        "evaluations": {
            "passed": eval_passed,
            "failed": eval_failed,
            "other": eval_other,
        },
        "people": dict(seeded.people),
        "tx": t,
        "hq": hq,
        "other": other,
    }


def _get_config(
    env: dict[str, Any],
    *,
    account: str = "platform",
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
        "/api/agent-config" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    key: str | None = None,
    account: str = "platform",
    org_code: str = "HQ",
) -> httpx.Response:
    seeded: Seeded = env["seeded"]
    headers = {"Idempotency-Key": key or f"ac-{uuid.uuid4().hex}"}
    return call(
        "POST",
        path,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
        headers=headers,
        json_body=body,
    )


def _save_body(env: dict[str, Any], version: int, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": str(env["agent_id"]),
        "expected_version": version,
        "tools": ["inventory_overview", "task_overview"],
        "zone": "Asia/Shanghai",
        "schedule": "30 8 * * 1-5",
        "budget": "2.5",
        "currency": "CNY",
        "identity_id": str(env["people"]["service_full"]),
        "max_outputs": 5,
        "timeout_seconds": 20,
    }
    body.update(changes)
    return body


def test_agent_config_save_validation_preview_binding_and_idempotency(
    config_env: dict[str, Any],
) -> None:
    seeded: Seeded = config_env["seeded"]
    agent_id = config_env["agent_id"]

    # 初始读取已发布历史版本
    initial = _get_config(config_env, params={"agent_id": str(agent_id)})
    assert initial.status_code == 200, initial.text
    first = initial.json()["items"][0]
    assert first["rev"] == 1
    assert first["state"] == "published"
    assert first["published_rev"] == 1
    assert first["tools"] == ["inventory_overview", "task_overview"]
    assert first["next_trigger_at"]

    expected_problem(_get_config(config_env, account="noperm"), 403, "DENIED")
    expected_problem(
        _get_config(
            config_env,
            account="other_platform",
            org_code="OTHER",
            params={"agent_id": str(agent_id)},
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 999),
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1),
            account="noperm",
        ),
        403,
        "DENIED",
    )
    # 工具清单不得超过服务身份：缺 tasks.read 时拒绝并列出缺项
    missing = _post(
        config_env,
        "/api/agent-config/save",
        _save_body(
            config_env,
            1,
            identity_id=str(config_env["people"]["service_limited"]),
        ),
    )
    body = expected_problem(missing, 422, "RULE_FAILED")
    assert "task_overview(tasks.read)" in body["message"]
    assert body["field"] == "tools"
    # 服务身份完全无授权
    none_resp = _post(
        config_env,
        "/api/agent-config/save",
        _save_body(
            config_env,
            1,
            identity_id=str(config_env["people"]["service_none"]),
        ),
    )
    none_body = expected_problem(none_resp, 422, "RULE_FAILED")
    assert "inventory_overview(inventory.read)" in none_body["message"]
    # 未知工具、时区、周期、预算/币种校验
    unknown = expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1, tools=["inventory_overview", "drop_database"]),
        ),
        422,
        "RULE_FAILED",
    )
    assert "drop_database" in unknown["message"]
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1, zone="Mars/Base"),
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1, schedule="61 * * * *"),
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1, schedule="0 6 * * * *"),
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1, identity_id=str(uuid.uuid4())),
        ),
        404,
        "NOT_VISIBLE",
    )
    # 校验失败零写入
    after_fail = _get_config(config_env, params={"agent_id": str(agent_id)}).json()["items"][0]
    assert after_fail["row_ver"] == first["row_ver"]
    assert after_fail["rev"] == 1

    # 合法保存草稿：预览下一次触发时间（Asia/Shanghai 工作日 08:30），不改变已发布行
    key = f"save-{uuid.uuid4().hex}"
    saved = _post(config_env, "/api/agent-config/save", _save_body(config_env, 1), key=key)
    assert saved.status_code == 200, saved.text
    saved_body = saved.json()
    assert saved_body["state"] == "draft"
    assert saved_body["id"] == str(agent_id)
    assert saved_body["row_ver"] == first["row_ver"] + 1
    item = _get_config(config_env, params={"agent_id": str(agent_id)}).json()["items"][0]
    assert item["rev"] == 2
    assert item["state"] == "draft"
    assert item["draft_rev"] == 2 and item["published_rev"] == 1
    assert item["tools"] == ["inventory_overview", "task_overview"]
    assert item["zone"] == "Asia/Shanghai" and item["schedule"] == "30 8 * * 1-5"
    assert item["budget"] == "2.5" and item["currency"] == "CNY"
    assert item["max_outputs"] == 5 and item["timeout_seconds"] == 20
    assert item["identity_id"] == str(config_env["people"]["service_full"])
    assert item["digest"].startswith("sha256:")
    now = datetime.now(UTC)
    next_trigger = datetime.fromisoformat(item["next_trigger_at"]).astimezone(
        ZoneInfo("Asia/Shanghai")
    )
    assert next_trigger.hour == 8 and next_trigger.minute == 30
    assert next_trigger.weekday() < 5
    assert now < next_trigger.astimezone(UTC) <= now + timedelta(days=4)
    history = {entry["rev"]: entry for entry in item["history"]}
    assert history[1]["state"] == "published"
    assert history[2]["state"] == "draft"
    # 已发布行镜像未被草稿修改
    agent_row = seeded.engine.connect()
    try:
        with seeded.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": str(seeded.tenant_id)},
            )
            row = conn.execute(
                text("SELECT rev, budget FROM ai.agent WHERE tenant_id = :t AND id = :id"),
                {"t": str(seeded.tenant_id), "id": str(agent_id)},
            ).one()
            assert int(row[0]) == 1 and str(row[1]) == "1.000000"
    finally:
        agent_row.close()

    # 幂等回放同键同载荷返回原结果；同键异载荷 409
    replay = _post(config_env, "/api/agent-config/save", _save_body(config_env, 1), key=key)
    assert replay.status_code == 200
    assert replay.json() == saved_body
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1, budget="9.9"),
            key=key,
        ),
        409,
        "CONFLICT",
    )

    # 再次保存更新同一草稿 rev2，切换时区/周期后预览下一次触发时间变化
    second = _post(
        config_env,
        "/api/agent-config/save",
        _save_body(
            config_env,
            saved_body["row_ver"],
            schedule="0 9 * * *",
            zone="America/New_York",
            budget="3",
        ),
    )
    assert second.status_code == 200, second.text
    item2 = _get_config(config_env, params={"agent_id": str(agent_id)}).json()["items"][0]
    assert item2["rev"] == 2 and item2["state"] == "draft"
    ny_trigger = datetime.fromisoformat(item2["next_trigger_at"]).astimezone(
        ZoneInfo("America/New_York")
    )
    assert ny_trigger.hour == 9 and ny_trigger.minute == 0
    assert now < ny_trigger.astimezone(UTC) <= now + timedelta(days=2)
    assert item2["budget"] == "3"
    audits = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "agent-config.save" and row["decision"] == "allow"
    ]
    assert audits
    assert "下次触发预览" in audits[-1]["reason"]
    assert "输出上限 5" in audits[-1]["reason"]


def test_agent_config_publish_rollback_binds_new_runs_and_keeps_inflight(
    config_env: dict[str, Any],
) -> None:
    seeded: Seeded = config_env["seeded"]
    agent_id = config_env["agent_id"]
    snapshot_id = config_env["sealed_snapshot"]

    saved = _post(config_env, "/api/agent-config/save", _save_body(config_env, 1))
    assert saved.status_code == 200, saved.text
    version = saved.json()["row_ver"]

    # 发布前校验：未通过评测 422、其他组织评测 404、不存在的评测 404、版本冲突 409
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/publish",
            {
                "id": str(agent_id),
                "expected_version": version,
                "evaluation_id": str(config_env["evaluations"]["failed"]),
            },
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/publish",
            {
                "id": str(agent_id),
                "expected_version": version,
                "evaluation_id": str(config_env["evaluations"]["other"]),
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/publish",
            {
                "id": str(agent_id),
                "expected_version": version,
                "evaluation_id": str(uuid.uuid4()),
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/publish",
            {
                "id": str(agent_id),
                "expected_version": version + 10,
                "evaluation_id": str(config_env["evaluations"]["passed"]),
            },
        ),
        409,
        "CONFLICT",
    )

    # 发布时若服务身份权限被撤销，拒绝发布并显示缺项，配置仍为草稿
    full_actions = ["inventory.read", "tasks.read", "risks.read", "tracking.read"]
    _run(
        seeded,
        """
        UPDATE gov.role_grant SET actions = CAST(:actions AS jsonb)
        WHERE tenant_id = :t AND person_id = :p AND org_id = :o
        """,
        {
            "actions": json.dumps(["inventory.read"]),
            "t": str(seeded.tenant_id),
            "p": str(config_env["people"]["service_full"]),
            "o": config_env["hq"],
        },
    )
    missing = _post(
        config_env,
        "/api/agent-config/publish",
        {
            "id": str(agent_id),
            "expected_version": version,
            "evaluation_id": str(config_env["evaluations"]["passed"]),
        },
    )
    missing_body = expected_problem(missing, 422, "RULE_FAILED")
    assert "task_overview(tasks.read)" in missing_body["message"]
    still_draft = _get_config(config_env, params={"agent_id": str(agent_id)}).json()["items"][0]
    assert still_draft["state"] == "draft" and still_draft["rev"] == 2
    _run(
        seeded,
        """
        UPDATE gov.role_grant SET actions = CAST(:actions AS jsonb)
        WHERE tenant_id = :t AND person_id = :p AND org_id = :o
        """,
        {
            "actions": json.dumps(full_actions),
            "t": str(seeded.tenant_id),
            "p": str(config_env["people"]["service_full"]),
            "o": config_env["hq"],
        },
    )

    # 发布成功：新版本生效，旧版本 superseded，ai.agent 镜像更新
    published = _post(
        config_env,
        "/api/agent-config/publish",
        {
            "id": str(agent_id),
            "expected_version": version,
            "evaluation_id": str(config_env["evaluations"]["passed"]),
        },
    )
    assert published.status_code == 200, published.text
    published_body = published.json()
    assert published_body["state"] == "published"
    assert published_body["row_ver"] == version + 1
    item = _get_config(config_env, params={"agent_id": str(agent_id)}).json()["items"][0]
    assert item["rev"] == 2 and item["state"] == "published"
    assert item["published_rev"] == 2 and "draft_rev" not in item
    assert item["evaluation_id"] == str(config_env["evaluations"]["passed"])
    assert item["budget"] == "2.5" and item["max_outputs"] == 5
    assert item["published_at"]
    history = {entry["rev"]: entry for entry in item["history"]}
    assert history[1]["state"] == "superseded"
    assert history[2]["state"] == "published"
    assert history[2]["evaluation_id"] == str(config_env["evaluations"]["passed"])
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        row = conn.execute(
            text(
                "SELECT rev, budget, identity_id, trigger_rule FROM ai.agent "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(agent_id)},
        ).mappings().one()
    assert int(row["rev"]) == 2 and str(row["budget"]) == "2.500000"
    cfg_json = row["trigger_rule"] if isinstance(row["trigger_rule"], dict) else json.loads(row["trigger_rule"])
    assert cfg_json["published_rev"] == 2
    assert cfg_json["published_config_hash"] == item["digest"]
    assert cfg_json["allowed_tools"] == ["inventory_overview", "task_overview"]

    # 新运行绑定审批后的配置摘要，回退不修改在途运行记录
    run_resp = _post(
        config_env,
        "/api/agents/run",
        {
            "id": str(agent_id),
            "expected_version": published_body["row_ver"],
            "snapshot_id": str(snapshot_id),
        },
    )
    assert run_resp.status_code == 202, run_resp.text
    job_id = run_resp.json()["job_id"]
    job = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token("platform", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job.status_code == 200
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        run_row = conn.execute(
            text(
                "SELECT id, config_hash, outcome FROM ai.run "
                "WHERE tenant_id = :t AND agent_id = :id ORDER BY created_at DESC LIMIT 1"
            ),
            {"t": str(seeded.tenant_id), "id": str(agent_id)},
        ).mappings().one()
    inflight_hash = run_row["config_hash"]
    assert inflight_hash.startswith("sha256:")
    assert inflight_hash != item["digest"]  # 网关对完整运行配置做独立摘要

    # 回退到 rev1：当前发布指针回到 rev1，rev2 标记 rolled_back，在途运行摘要不变
    rolled = _post(
        config_env,
        "/api/agent-config/rollback",
        {
            "id": str(agent_id),
            "expected_version": published_body["row_ver"],
            "rev": 1,
            "reason": "新配置召回未达预期，回退稳定版",
        },
    )
    assert rolled.status_code == 200, rolled.text
    rolled_body = rolled.json()
    assert rolled_body["state"] == "rolled_back"
    assert rolled_body["row_ver"] == published_body["row_ver"] + 1
    after_rollback = _get_config(config_env, params={"agent_id": str(agent_id)}).json()["items"][0]
    assert after_rollback["rev"] == 1 and after_rollback["state"] == "published"
    assert after_rollback["published_rev"] == 1
    assert after_rollback["tools"] == ["inventory_overview", "task_overview"]
    assert after_rollback["budget"] == "1"
    assert "回退稳定版" in after_rollback["rollback_reason"]
    history_after = {entry["rev"]: entry for entry in after_rollback["history"]}
    assert history_after[1]["state"] == "published"
    assert history_after[2]["state"] == "rolled_back"
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        agent_after = conn.execute(
            text("SELECT rev, budget FROM ai.agent WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(agent_id)},
        ).mappings().one()
        run_after = conn.execute(
            text("SELECT config_hash FROM ai.run WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": str(run_row["id"])},
        ).mappings().one()
    assert int(agent_after["rev"]) == 1 and str(agent_after["budget"]) == "1.000000"
    assert run_after["config_hash"] == inflight_hash

    # 校验错误：未知修订 404；草稿不可回退且不可发布未通过评测
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/rollback",
            {
                "id": str(agent_id),
                "expected_version": rolled_body["row_ver"],
                "rev": 99,
                "reason": "不存在修订",
            },
        ),
        404,
        "NOT_VISIBLE",
    )
    new_draft = _post(
        config_env,
        "/api/agent-config/save",
        _save_body(config_env, rolled_body["row_ver"], budget="4"),
    )
    assert new_draft.status_code == 200, new_draft.text
    draft_version = new_draft.json()["row_ver"]
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/rollback",
            {
                "id": str(agent_id),
                "expected_version": draft_version,
                "rev": 3,
                "reason": "不能回退草稿",
            },
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/publish",
            {
                "id": str(agent_id),
                "expected_version": draft_version,
                "evaluation_id": str(config_env["evaluations"]["failed"]),
            },
        ),
        422,
        "RULE_FAILED",
    )
    # 无草稿可发布的冲突：先发布 rev3，再直接 publish
    published3 = _post(
        config_env,
        "/api/agent-config/publish",
        {
            "id": str(agent_id),
            "expected_version": draft_version,
            "evaluation_id": str(config_env["evaluations"]["passed"]),
        },
    )
    assert published3.status_code == 200, published3.text
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/publish",
            {
                "id": str(agent_id),
                "expected_version": published3.json()["row_ver"],
                "evaluation_id": str(config_env["evaluations"]["passed"]),
            },
        ),
        409,
        "CONFLICT",
    )
    # 回退审计与发布审计
    ops = {row["operation"] for row in seeded.audit_rows() if row["decision"] == "allow"}
    assert "agent-config.publish" in ops and "agent-config.rollback" in ops
    rollback_audit = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "agent-config.rollback" and row["decision"] == "allow"
    ][-1]
    assert "在途运行保留原 config_hash" in rollback_audit["reason"]


def test_agent_config_list_filters_pagination_org_isolation_and_evaluations(
    config_env: dict[str, Any],
) -> None:
    seeded: Seeded = config_env["seeded"]
    agent_id = config_env["agent_id"]
    other_id = config_env["other_agent"]

    page = _get_config(config_env)
    assert page.status_code == 200, page.text
    body = page.json()
    assert [item["id"] for item in body["items"]] == [str(agent_id)]
    assert {ev["id"] for ev in body["evaluations"]} == {
        str(config_env["evaluations"]["passed"]),
        str(config_env["evaluations"]["failed"]),
    }
    assert all(ev["snapshot_id"] == str(config_env["sealed_snapshot"]) for ev in body["evaluations"])
    identities = {entry["id"]: entry for entry in body["identities"]}
    full_identity = identities[str(config_env["people"]["service_full"])]
    assert "inventory_overview" in full_identity["allowed_tools"]
    assert "task_overview" in full_identity["allowed_tools"]
    limited_identity = identities[str(config_env["people"]["service_limited"])]
    assert limited_identity["allowed_tools"] == ["inventory_overview"]
    assert str(config_env["people"]["service_none"]) not in identities

    # 其他组织只看到自己的智能体与评测
    other_page = _get_config(config_env, account="other_platform", org_code="OTHER")
    assert other_page.status_code == 200
    other_body = other_page.json()
    assert [item["id"] for item in other_body["items"]] == [str(other_id)]
    assert [ev["id"] for ev in other_body["evaluations"]] == [str(config_env["evaluations"]["other"])]
    other_identities = {entry["id"]: entry for entry in other_body["identities"]}
    assert str(config_env["people"]["other_service"]) in other_identities
    assert other_identities[str(config_env["people"]["other_service"])]["allowed_tools"] == [
        "inventory_overview"
    ]
    assert str(config_env["people"]["service_full"]) not in other_identities
    assert str(config_env["people"]["service_limited"]) not in other_identities

    # 游标分页与稳定顺序（同组织新建第二个智能体）
    second_agent = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO ai.agent
          (tenant_id, id, identity_id, name, rev, trigger_rule, budget, currency)
        VALUES (:t, :id, :identity, '第二个巡检智能体', 1, CAST(:tr AS jsonb), 1, 'CNY')
        """,
        {
            "t": str(seeded.tenant_id),
            "id": str(second_agent),
            "identity": str(config_env["people"]["service_full"]),
            "tr": json.dumps({"org_id": config_env["hq"], "state": "active"}),
        },
    )
    p1 = _get_config(config_env, params={"limit": 1}).json()
    assert len(p1["items"]) == 1 and p1["next_cursor"]
    p2 = _get_config(config_env, params={"limit": 1, "cursor": p1["next_cursor"]}).json()
    assert len(p2["items"]) == 1 and "next_cursor" not in p2
    assert {p1["items"][0]["id"], p2["items"][0]["id"]} == {str(agent_id), str(second_agent)}

    expected_problem(_get_config(config_env, params={"agent_id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(
        _get_config(config_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(_get_config(config_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get_config(
            config_env,
            params={"from_at": "2026-12-02T00:00:00+00:00", "to_at": "2026-12-01T00:00:00+00:00"},
        ),
        400,
        "BAD_INPUT",
    )
    # 其他组织主体不能保存/发布/回退本组织智能体
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/save",
            _save_body(config_env, 1),
            account="other_platform",
            org_code="OTHER",
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            config_env,
            "/api/agent-config/rollback",
            {
                "id": str(agent_id),
                "expected_version": 1,
                "rev": 1,
                "reason": "越权回退",
            },
            account="other_platform",
            org_code="OTHER",
        ),
        404,
        "NOT_VISIBLE",
    )
