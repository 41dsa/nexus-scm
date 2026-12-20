"""P48 AI 运行日志测试。

覆盖：关联号/运行号/智能体/结果/时间过滤与分页；按组织隔离与费用字段权限；工具参数
写入与读取双重脱敏（金额、价格、token 等）；步骤耗时、错误与引用展示；只读步骤重放
生成关联原运行的新记录且不重复触发已成功写入步骤，写步骤与含敏感参数步骤禁止重放；
导出运行证据包含模型标识、人工修订、脱敏工具参数与引用，版本冲突、幂等、权限校验。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.core.storage import LocalObjectStore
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
            "manifest": f"manifest-rn-{snapshot_id.hex[:6]}",
            "archive": f"archive-rn-{snapshot_id.hex[:6]}",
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
def run_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("admin", "viewer", "limited", "noperm", "other_admin"):
        seeded.create_person(person)
    admin_actions = [
        "runs.read",
        "runs.replay",
        "runs.export",
        "jobs.read",
        "risks.read",
        "inventory.read",
        "savings.read",
        "tracking.read",
        "knowledge.read",
    ]
    seeded.grant("admin", "HQ", "platform_admin", admin_actions, ["*"])
    seeded.grant("viewer", "HQ", "run_viewer", ["runs.read", "jobs.read"], ["*"])
    seeded.grant("limited", "HQ", "run_qty", ["runs.read"], ["quantity"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other_admin", "OTHER", "other_platform_admin", admin_actions, ["*"])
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
        VALUES (:t, :id, :org, 'ERP', 'rn-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-rn', 1, 10, 10, 10, 'ready')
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
    agent_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO ai.agent
          (tenant_id, id, identity_id, name, rev, trigger_rule, budget, currency)
        VALUES (:t, :id, :identity, 'run-log-agent', 1, '{}'::jsonb, 10, 'CNY')
        """,
        {"t": t, "id": str(agent_id), "identity": str(seeded.people["admin"])},
    )
    doc_rows = []
    for source_key, content in (
        ("SOP-RUN-01", "运行日志核对：脱敏参数与证据导出规范。"),
        ("SOP-RUN-02", "重放仅允许只读步骤，写操作不得重复触发。"),
    ):
        doc_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO ai.doc
              (tenant_id, id, org_id, reviewer_id, source_key, rev, object_key,
               valid_from, valid_to, state, review_reason, created_by, reviewed_at)
            VALUES (:t, :id, :org, :reviewer, :key, 1, :obj, :vf, :vt,
                    'active', '审核通过', :creator, :vf)
            """,
            {
                "t": t,
                "id": str(doc_id),
                "org": hq,
                "reviewer": str(seeded.people["admin"]),
                "key": source_key,
                "obj": f"{t}/{hq}/{doc_id}.txt",
                "vf": datetime(2026, 12, 1, tzinfo=UTC),
                "vt": datetime(2027, 6, 30, tzinfo=UTC),
                "creator": str(seeded.people["admin"]),
            },
        )
        _run(
            seeded,
            "INSERT INTO ai.chunk (tenant_id, doc_id, seq, content) VALUES (:t, :doc, 1, :content)",
            {"t": t, "doc": str(doc_id), "content": content},
        )
        doc_rows.append((doc_id, source_key))
    doc1, doc2 = doc_rows[0][0], doc_rows[1][0]
    _run(
        seeded,
        """
        INSERT INTO risk.risk
          (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at, state)
        VALUES (:t, :id, :org, :owner, 'run-replay-risk', 2, :detected, 'open')
        """,
        {
            "t": t,
            "id": str(uuid.uuid4()),
            "org": hq,
            "owner": str(seeded.people["admin"]),
            "detected": datetime(2026, 12, 19, tzinfo=UTC),
        },
    )

    def insert_run(
        *,
        run_id: uuid.UUID,
        org_id: str,
        actor_key: str,
        snapshot_for: uuid.UUID,
        trace: str,
        model: str,
        config_hash: str,
        cost: str,
        tokens: int,
        outcome: str,
        answer: str,
        created_at: datetime,
        started_at: datetime,
        finished_at: datetime,
        duration_ms: int,
        manual_revision: str | None = None,
    ) -> None:
        _run(
            seeded,
            """
            INSERT INTO ai.run
              (tenant_id, id, agent_id, actor_id, snapshot_id, model, config_hash,
               cost, currency, tokens, outcome, answer, details, org_id, trace,
               created_at, started_at, finished_at, duration_ms,
               manual_revision, revised_by, revised_at)
            VALUES (:t, :id, :agent, :actor, :snap, :model, :config_hash,
                    :cost, 'CNY', :tokens, :outcome, :answer, '{}'::jsonb, :org, :trace,
                    :created_at, :started_at, :finished_at, :duration_ms,
                    :manual_revision, :revised_by, :revised_at)
            """,
            {
                "t": t,
                "id": str(run_id),
                "agent": str(agent_id),
                "actor": str(seeded.people[actor_key]),
                "snap": str(snapshot_for),
                "model": model,
                "config_hash": config_hash,
                "cost": cost,
                "tokens": tokens,
                "outcome": outcome,
                "answer": answer,
                "org": org_id,
                "trace": trace,
                "created_at": created_at,
                "started_at": started_at,
                "finished_at": finished_at,
                "duration_ms": duration_ms,
                "manual_revision": manual_revision,
                "revised_by": str(seeded.people[actor_key]) if manual_revision else None,
                "revised_at": finished_at if manual_revision else None,
            },
        )

    def insert_call(
        run_id: uuid.UUID,
        *,
        step: int,
        tool: str,
        outcome: str,
        args_hash: str,
        request_key: str,
        params: dict[str, Any],
        is_write: bool,
        duration_ms: int,
        error_text: str | None,
        started_at: datetime,
        finished_at: datetime,
    ) -> uuid.UUID:
        call_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO ai.tool_call
              (tenant_id, id, run_id, step, tool, args_hash, outcome, request_key,
               params, duration_ms, is_write, error_text, started_at, finished_at)
            VALUES (:t, :id, :run, :step, :tool, :args_hash, :outcome, :key,
                    CAST(:params AS jsonb), :duration_ms, :is_write, :error_text,
                    :started_at, :finished_at)
            """,
            {
                "t": t,
                "id": str(call_id),
                "run": str(run_id),
                "step": step,
                "tool": tool,
                "args_hash": args_hash,
                "outcome": outcome,
                "key": request_key,
                "params": json.dumps(params, ensure_ascii=False),
                "duration_ms": duration_ms,
                "is_write": is_write,
                "error_text": error_text,
                "started_at": started_at,
                "finished_at": finished_at,
            },
        )
        return call_id

    def insert_cite(run_id: uuid.UUID, doc_id: uuid.UUID, fragment: str) -> None:
        _run(
            seeded,
            """
            INSERT INTO ai.cite
              (tenant_id, id, run_id, doc_id, locator, fragment, source_at, invalid)
            VALUES (:t, :id, :run, :doc, :locator, :fragment, :source_at, false)
            """,
            {
                "t": t,
                "id": str(uuid.uuid4()),
                "run": str(run_id),
                "doc": str(doc_id),
                "locator": f"doc:{doc_id}:chunk:1",
                "fragment": fragment,
                "source_at": datetime(2026, 12, 1, tzinfo=UTC),
            },
        )

    r1 = uuid.uuid4()
    t0 = datetime(2026, 12, 20, 11, 0, tzinfo=UTC)
    insert_run(
        run_id=r1,
        org_id=hq,
        actor_key="admin",
        snapshot_for=sealed_snapshot,
        trace="tr-chain-001",
        model="nexus-local/assistant-1",
        config_hash="cfg-r1",
        cost="0.123",
        tokens=120,
        outcome="partial",
        answer="外部写入成功，后续只读步骤失败",
        created_at=t0,
        started_at=t0,
        finished_at=t0.replace(second=1),
        duration_ms=1500,
        manual_revision="人工复核：写入回执已对账，仅重放只读步骤",
    )
    c1 = insert_call(
        r1,
        step=1,
        tool="external_write_order",
        outcome="ok",
        args_hash="h-write",
        request_key="AI-r1-01",
        params={"order_no": "SO-1", "amount": "1000", "api_token": "secret-token-abc"},
        is_write=True,
        duration_ms=400,
        error_text=None,
        started_at=t0,
        finished_at=t0.replace(second=1),
    )
    c2 = insert_call(
        r1,
        step=2,
        tool="risk_overview",
        outcome="error",
        args_hash="h-risk",
        request_key="AI-r1-02",
        params={"level": 2},
        is_write=False,
        duration_ms=300,
        error_text="工具执行失败：RuntimeError: risk timeout",
        started_at=t0,
        finished_at=t0.replace(second=1),
    )
    insert_cite(r1, doc1, "运行日志核对：脱敏参数与证据导出规范。")
    r2 = uuid.uuid4()
    t1 = datetime(2026, 12, 20, 11, 5, tzinfo=UTC)
    insert_run(
        run_id=r2,
        org_id=hq,
        actor_key="admin",
        snapshot_for=sealed_snapshot,
        trace="tr-chain-001",
        model="nexus-local/assistant-1",
        config_hash="cfg-r2",
        cost="0.02",
        tokens=40,
        outcome="ok",
        answer="库存查询完成",
        created_at=t1,
        started_at=t1,
        finished_at=t1.replace(second=1),
        duration_ms=120,
    )
    insert_call(
        r2,
        step=1,
        tool="inventory_overview",
        outcome="ok",
        args_hash="h-inv",
        request_key="AI-r2-01",
        params={"material_code": "MCU-1", "site_code": "S1", "price": "99"},
        is_write=False,
        duration_ms=120,
        error_text=None,
        started_at=t1,
        finished_at=t1.replace(second=1),
    )
    insert_cite(r2, doc2, "重放仅允许只读步骤，写操作不得重复触发。")
    r3 = uuid.uuid4()
    t2 = datetime(2026, 12, 20, 11, 10, tzinfo=UTC)
    insert_run(
        run_id=r3,
        org_id=other,
        actor_key="other_admin",
        snapshot_for=other_snapshot,
        trace="tr-other-001",
        model="nexus-local/assistant-1",
        config_hash="cfg-r3",
        cost="0.5",
        tokens=50,
        outcome="ok",
        answer="其他组织运行",
        created_at=t2,
        started_at=t2,
        finished_at=t2.replace(second=1),
        duration_ms=60,
    )
    insert_call(
        r3,
        step=1,
        tool="inventory_overview",
        outcome="ok",
        args_hash="h-other",
        request_key="AI-r3-01",
        params={"material_code": "OTHER"},
        is_write=False,
        duration_ms=60,
        error_text=None,
        started_at=t2,
        finished_at=t2.replace(second=1),
    )
    return {
        "seeded": seeded,
        "sealed_snapshot": sealed_snapshot,
        "unsealed_snapshot": unsealed_snapshot,
        "other_snapshot": other_snapshot,
        "agent_id": agent_id,
        "runs": {"r1": r1, "r2": r2, "r3": r3},
        "calls": {"c1": c1, "c2": c2},
        "docs": {"doc1": doc1, "doc2": doc2},
    }


def _get(
    env: dict[str, Any],
    *,
    account: str = "admin",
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
        "/api/runs" + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _post(
    env: dict[str, Any],
    path: str,
    body: dict[str, Any],
    *,
    account: str = "admin",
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


def _job(env: dict[str, Any], job_id: str, *, account: str = "admin", org_code: str = "HQ") -> dict[str, Any]:
    seeded: Seeded = env["seeded"]
    resp = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_runs_trace_listing_redaction_durations_filters_org_and_fields(
    run_env: dict[str, Any],
) -> None:
    seeded: Seeded = run_env["seeded"]
    runs = run_env["runs"]
    resp = _get(run_env)
    assert resp.status_code == 200, resp.text
    raw_text = resp.text
    page = resp.json()
    assert len(page["items"]) == 2
    assert [item["id"] for item in page["items"]] == [str(runs["r2"]), str(runs["r1"])]
    assert str(runs["r3"]) not in {item["id"] for item in page["items"]}
    items = {item["id"]: item for item in page["items"]}
    r1 = items[str(runs["r1"])]
    assert r1["model"] == "nexus-local/assistant-1"
    assert r1["trace"] == "tr-chain-001"
    assert r1["outcome"] == "partial"
    assert r1["cost"] == "0.123"
    assert r1["currency"] == "CNY"
    assert r1["tokens"] == 120
    assert r1["duration_ms"] == 1500
    assert r1["tool_count"] == 2
    assert r1["error_tool_call_count"] == 1
    assert r1["write_tool_call_count"] == 1
    assert "external_write_order" in r1["tool"]
    assert "risk_overview" in r1["tool"]
    assert r1["manual_revision"] == "人工复核：写入回执已对账，仅重放只读步骤"
    assert r1["revised_by"] == str(seeded.people["admin"])
    assert r1["revised_at"] is not None
    assert r1["agent_name"] == "run-log-agent"
    assert r1["snapshot_id"] == str(run_env["sealed_snapshot"])
    assert r1["digest"].startswith("sha256:")
    calls = {call["step"]: call for call in r1["tool_calls"]}
    write_call = calls[1]
    assert write_call["tool"] == "external_write_order"
    assert write_call["is_write"] is True
    assert write_call["duration_ms"] == 400
    assert write_call["params"]["order_no"] == "SO-1"
    assert write_call["params"]["amount"] == "[REDACTED]"
    assert write_call["params"]["api_token"] == "[REDACTED]"
    assert set(write_call["redacted_fields"]) == {"amount", "api_token"}
    risk_call = calls[2]
    assert risk_call["tool"] == "risk_overview"
    assert risk_call["outcome"] == "error"
    assert risk_call["is_write"] is False
    assert risk_call["duration_ms"] == 300
    assert risk_call["params"] == {"level": 2}
    assert risk_call["error_text"] == "工具执行失败：RuntimeError: risk timeout"
    assert "secret-token-abc" not in raw_text
    assert '"1000"' not in raw_text
    assert len(r1["citations"]) == 1
    assert r1["citations"][0]["source_key"] == "SOP-RUN-01"
    assert r1["source_ids"] == [str(run_env["docs"]["doc1"])]
    r2 = items[str(runs["r2"])]
    assert r2["outcome"] == "ok"
    assert r2["cost"] == "0.02"
    assert r2["tokens"] == 40
    assert r2["duration_ms"] == 120
    r2_call = r2["tool_calls"][0]
    assert r2_call["tool"] == "inventory_overview"
    assert r2_call["params"]["material_code"] == "MCU-1"
    assert r2_call["params"]["site_code"] == "S1"
    assert r2_call["params"]["price"] == "[REDACTED]"
    assert r2_call["redacted_fields"] == ["price"]
    assert r2["source_ids"] == [str(run_env["docs"]["doc2"])]
    summary = page["summary"]
    assert summary["run_count"] == 2
    assert summary["ok_count"] == 1
    assert summary["error_tool_calls"] == 1
    assert summary["write_tool_calls"] == 1
    assert summary["replayed_count"] == 0
    assert summary["total_tokens"] == 160
    assert summary["cost_totals"] == [{"currency": "CNY", "amount": "0.143"}]
    assert any(agent["name"] == "run-log-agent" for agent in page["agents"])
    assert page["snapshot_id"] == str(run_env["sealed_snapshot"])

    by_trace = _get(run_env, params={"trace": "tr-chain-001"}).json()
    assert {item["id"] for item in by_trace["items"]} == {str(runs["r1"]), str(runs["r2"])}
    assert _get(run_env, params={"trace": "tr-other-001"}).json()["items"] == []
    by_run = _get(run_env, params={"run_id": str(runs["r1"])}).json()
    assert [item["id"] for item in by_run["items"]] == [str(runs["r1"])]
    by_call_id = _get(run_env, params={"id": str(run_env["calls"]["c2"])}).json()
    assert [item["id"] for item in by_call_id["items"]] == [str(runs["r1"])]
    by_outcome = _get(run_env, params={"outcome": "partial"}).json()
    assert [item["id"] for item in by_outcome["items"]] == [str(runs["r1"])]
    by_agent = _get(run_env, params={"agent_id": str(run_env["agent_id"])}).json()
    assert len(by_agent["items"]) == 2
    by_time = _get(
        run_env,
        params={
            "from_at": "2026-12-20T11:01:00+00:00",
            "to_at": "2026-12-20T11:10:00+00:00",
        },
    ).json()
    assert [item["id"] for item in by_time["items"]] == [str(runs["r2"])]
    by_snapshot = _get(
        run_env, params={"snapshot_id": str(run_env["sealed_snapshot"])}
    ).json()
    assert len(by_snapshot["items"]) == 2

    collected: list[str] = []
    cursor: str | None = None
    for _ in range(3):
        params: dict[str, Any] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        slice_page = _get(run_env, params=params).json()
        collected.extend(item["id"] for item in slice_page["items"])
        assert slice_page["summary"]["run_count"] == 2
        cursor = slice_page.get("next_cursor")
        if not cursor:
            break
    assert cursor is None
    assert collected == [str(runs["r2"]), str(runs["r1"])]

    expected_problem(_get(run_env, account="limited"), 403, "DENIED")
    expected_problem(_get(run_env, account="noperm"), 403, "DENIED")
    other = _get(run_env, account="other_admin", org_code="OTHER").json()
    assert [item["id"] for item in other["items"]] == [str(runs["r3"])]
    assert other["snapshot_id"] == str(run_env["other_snapshot"])
    expected_problem(
        _get(run_env, params={"snapshot_id": str(run_env["unsealed_snapshot"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(run_env, params={"snapshot_id": str(run_env["other_snapshot"])}),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(_get(run_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(_get(run_env, params={"run_id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(_get(run_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(
        _get(run_env, params={"from_at": "2026-12-20T00:00:00"}), 400, "BAD_INPUT"
    )
    expected_problem(
        _get(
            run_env,
            params={
                "from_at": "2026-12-20T02:00:00+00:00",
                "to_at": "2026-12-20T01:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    assert any(
        row["operation"] == "runs.read" and row["decision"] == "deny"
        for row in seeded.audit_rows()
    )


def test_runs_replay_read_only_no_duplicate_write_and_guards(run_env: dict[str, Any]) -> None:
    seeded: Seeded = run_env["seeded"]
    runs = run_env["runs"]
    r1_before = _get(run_env, params={"run_id": str(runs["r1"])}).json()["items"][0]
    write_replay = _post(
        run_env,
        "/api/runs/replay",
        {"id": str(runs["r1"]), "expected_version": r1_before["row_ver"], "step": 1},
    )
    body = expected_problem(write_replay, 422, "RULE_FAILED")
    assert "写操作步骤禁止重放" in body["message"]
    r2_item = _get(run_env, params={"run_id": str(runs["r2"])}).json()["items"][0]
    sensitive_replay = _post(
        run_env,
        "/api/runs/replay",
        {"id": str(runs["r2"]), "expected_version": r2_item["row_ver"], "step": 1},
    )
    sensitive_body = expected_problem(sensitive_replay, 422, "RULE_FAILED")
    assert "敏感或已脱敏字段" in sensitive_body["message"]
    expected_problem(
        _post(
            run_env,
            "/api/runs/replay",
            {"id": str(runs["r1"]), "expected_version": 1, "step": 2},
            account="viewer",
        ),
        403,
        "DENIED",
    )
    expected_problem(
        _post(
            run_env,
            "/api/runs/replay",
            {"id": str(runs["r1"]), "expected_version": 1, "step": 2},
            account="other_admin",
            org_code="OTHER",
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            run_env,
            "/api/runs/replay",
            {"id": str(runs["r1"]), "expected_version": 99, "step": 2},
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _post(
            run_env,
            "/api/runs/replay",
            {"id": str(runs["r1"]), "expected_version": r1_before["row_ver"], "step": 999},
        ),
        404,
        "NOT_VISIBLE",
    )
    no_key = call(
        "POST",
        "/api/runs/replay",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={"id": str(runs["r1"]), "expected_version": r1_before["row_ver"], "step": 2},
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    count_before = _run(
        seeded,
        "SELECT count(*) FROM ai.run WHERE tenant_id = :t",
        {"t": str(seeded.tenant_id)},
    )
    write_calls_before = _run(
        seeded,
        "SELECT count(*) FROM ai.tool_call WHERE tenant_id = :t AND tool = 'external_write_order'",
        {"t": str(seeded.tenant_id)},
    )
    key = f"replay-{uuid.uuid4().hex}"
    replay = _post(
        run_env,
        "/api/runs/replay",
        {"id": str(runs["r1"]), "expected_version": r1_before["row_ver"], "step": 2},
        key=key,
    )
    assert replay.status_code == 202, replay.text
    job_id = replay.json()["job_id"]
    job = _job(run_env, job_id)
    assert job["state"] == "succeeded"
    assert len(job["result_ids"]) == 1
    new_run_id = job["result_ids"][0]
    assert new_run_id != str(runs["r1"])
    new_item = _get(run_env, params={"run_id": new_run_id}).json()["items"][0]
    assert new_item["outcome"] == "replayed"
    assert new_item["replay_of"] == str(runs["r1"])
    assert new_item["replay_step"] == 2
    assert new_item["model"] == r1_before["model"]
    assert new_item["trace"] == "tr-chain-001"
    assert new_item["cost"] == "0"
    assert new_item["tokens"] == 0
    assert new_item["tool_count"] == 1
    assert new_item["write_tool_call_count"] == 0
    assert new_item["error_tool_call_count"] == 0
    assert new_item["tool_calls"][0]["tool"] == "risk_overview"
    assert new_item["tool_calls"][0]["step"] == 1
    assert new_item["tool_calls"][0]["outcome"] == "ok"
    assert new_item["tool_calls"][0]["is_write"] is False
    assert new_item["tool_calls"][0]["params"] == {"level": 2}
    assert all(call["tool"] != "external_write_order" for call in new_item["tool_calls"])
    assert len(new_item["citations"]) == 1
    assert new_item["citations"][0]["locator"] == r1_before["citations"][0]["locator"]
    assert new_item["citations"][0]["invalid"] is False
    assert new_item["source_ids"] == [str(run_env["docs"]["doc1"])]

    r1_after = _get(run_env, params={"run_id": str(runs["r1"])}).json()["items"][0]
    assert r1_after["row_ver"] == r1_before["row_ver"]
    assert r1_after["tool_calls"] == r1_before["tool_calls"]
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM ai.run WHERE tenant_id = :t",
            {"t": str(seeded.tenant_id)},
        )
        == count_before + 1
    )
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM ai.tool_call WHERE tenant_id = :t AND tool = 'external_write_order'",
            {"t": str(seeded.tenant_id)},
        )
        == write_calls_before
    )
    assert (
        _run(
            seeded,
            "SELECT count(*) FROM ai.tool_call WHERE tenant_id = :t AND run_id = :r",
            {"t": str(seeded.tenant_id), "r": new_run_id},
        )
        == 1
    )
    replay_again = _post(
        run_env,
        "/api/runs/replay",
        {"id": str(runs["r1"]), "expected_version": r1_before["row_ver"], "step": 2},
        key=key,
    )
    assert replay_again.status_code == 202
    assert replay_again.json()["job_id"] == job_id
    expected_problem(
        _post(
            run_env,
            "/api/runs/replay",
            {"id": str(runs["r1"]), "expected_version": r1_before["row_ver"], "step": 1},
            key=key,
        ),
        409,
        "CONFLICT",
    )
    allowed = [
        row
        for row in seeded.audit_rows()
        if row["operation"] == "runs.replay" and row["decision"] == "allow"
    ]
    assert allowed and "只读重放" in allowed[0]["reason"]


def test_runs_export_evidence_includes_model_manual_revision_and_redacted_params(
    run_env: dict[str, Any],
) -> None:
    seeded: Seeded = run_env["seeded"]
    runs = run_env["runs"]
    r1 = _get(run_env, params={"run_id": str(runs["r1"])}).json()["items"][0]
    payload = {
        "id": str(runs["r1"]),
        "expected_version": r1["row_ver"],
        "reason": "审计抽检运行证据",
    }
    expected_problem(
        _post(run_env, "/api/runs/export", payload, account="viewer"), 403, "DENIED"
    )
    expected_problem(
        _post(run_env, "/api/runs/export", payload, account="limited"), 403, "DENIED"
    )
    expected_problem(
        _post(
            run_env,
            "/api/runs/export",
            payload,
            account="other_admin",
            org_code="OTHER",
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(run_env, "/api/runs/export", {**payload, "expected_version": 99}),
        409,
        "CONFLICT",
    )
    no_key = call(
        "POST",
        "/api/runs/export",
        token=seeded.token("admin", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=payload,
    )
    expected_problem(no_key, 400, "BAD_INPUT")
    key = f"export-{uuid.uuid4().hex}"
    exported = _post(run_env, "/api/runs/export", payload, key=key)
    assert exported.status_code == 202, exported.text
    job_id = exported.json()["job_id"]
    job = _job(run_env, job_id)
    assert job["state"] == "succeeded"
    assert job["result_ids"] == [str(runs["r1"])]
    file_id = job["file_id"]
    raw = LocalObjectStore().get_bytes(file_id)
    assert raw is not None
    text_value = raw.decode("utf-8")
    assert "secret-token-abc" not in text_value
    assert '"1000"' not in text_value
    evidence = json.loads(text_value)
    assert evidence["schema"] == "nexus-run-evidence/v1"
    assert evidence["reason"] == "审计抽检运行证据"
    assert evidence["authorized_org"] == str(seeded.orgs["HQ"])
    assert evidence["run"]["id"] == str(runs["r1"])
    assert evidence["run"]["model"] == "nexus-local/assistant-1"
    assert evidence["run"]["trace"] == "tr-chain-001"
    assert evidence["run"]["manual_revision"] == "人工复核：写入回执已对账，仅重放只读步骤"
    assert evidence["run"]["revised_by"] == str(seeded.people["admin"])
    assert evidence["run"]["revised_at"] is not None
    assert evidence["run"]["outcome"] == "partial"
    assert len(evidence["tool_calls"]) == 2
    write_call = next(call for call in evidence["tool_calls"] if call["step"] == 1)
    assert write_call["params"]["amount"] == "[REDACTED]"
    assert write_call["params"]["api_token"] == "[REDACTED]"
    assert write_call["params"]["order_no"] == "SO-1"
    assert set(write_call["redacted_fields"]) == {"amount", "api_token"}
    risk_call = next(call for call in evidence["tool_calls"] if call["step"] == 2)
    assert risk_call["error_text"] == "工具执行失败：RuntimeError: risk timeout"
    assert evidence["citations"][0]["source_key"] == "SOP-RUN-01"
    assert any(
        call["tool"] == "external_write_order" and call["is_write"] is True
        for call in evidence["tool_calls"]
    )
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        file_meta = conn.execute(
            text(
                "SELECT classification, org_id, digest FROM gov.file_ref "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": file_id},
        ).one()
        assert file_meta[0] == "run_export"
        assert file_meta[1] == seeded.orgs["HQ"]
    assert any(
        row["operation"] == "runs.export" and row["decision"] == "allow"
        for row in seeded.audit_rows()
    )
    replay = _post(run_env, "/api/runs/export", payload, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    expected_problem(
        _post(run_env, "/api/runs/export", {**payload, "reason": "修改理由"}, key=key),
        409,
        "CONFLICT",
    )
