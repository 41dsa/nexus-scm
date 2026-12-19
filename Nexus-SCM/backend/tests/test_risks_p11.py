"""P11 风险监控 / 事件中心测试。

覆盖：负责人+状态组合筛选、等级与关键字筛选、按等级/截止日稳定排序与分页；
批量指派逐条检查对象权限/版本/状态，已关闭或版本变化仅跳过该条并列出原因；
成功指派更新负责人、处理状态与协同任务；授权导出包含全量命中行、快照时间、
条件与行数且防 CSV 公式注入；组织隔离与权限、幂等与错误校验。
"""

from __future__ import annotations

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
            "manifest": f"manifest-risk-{snapshot_id.hex[:6]}",
            "archive": f"archive-risk-{snapshot_id.hex[:6]}",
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
def risk_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in (
        "owner_a",
        "owner_b",
        "owner_c",
        "viewer",
        "operator",
        "limited",
        "noperm",
        "other_operator",
        "other_owner",
        "inactive_owner",
    ):
        seeded.create_person(person, state="disabled" if person == "inactive_owner" else "active")
    seeded.grant("owner_a", "HQ", "buyer_a", ["risks.read"], ["*"])
    seeded.grant("owner_b", "HQ", "planner_b", ["risks.read"], ["*"])
    seeded.grant("owner_c", "HQ", "finance_c", ["risks.read"], ["*"])
    seeded.grant("viewer", "HQ", "risk_viewer", ["risks.read"], ["*"])
    seeded.grant(
        "operator",
        "HQ",
        "risk_operator",
        ["risks.read", "risks.assign", "risks.export", "jobs.read", "files.download"],
        ["*"],
    )
    seeded.grant("limited", "HQ", "risk_limited", ["risks.read"], ["quantity"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant(
        "other_operator",
        "OTHER",
        "other_risk_operator",
        ["risks.read", "risks.assign", "risks.export", "jobs.read"],
        ["*"],
    )
    seeded.grant("other_owner", "OTHER", "other_owner", ["risks.read"], ["*"])
    seeded.grant("inactive_owner", "HQ", "inactive", ["risks.read"], ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    _run(
        seeded,
        """
        INSERT INTO gov.connector
          (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
        VALUES (:t, :id, :org, 'ERP', 'risk-batch', 'vault://demo/erp', 'daily', 0)
        """,
        {"t": t, "id": str(connector_id), "org": hq},
    )
    _run(
        seeded,
        """
        INSERT INTO gov.batch
          (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
        VALUES (:t, :id, :conn, 'chk-risk', 1, 10, 10, 10, 'ready')
        """,
        {"t": t, "id": str(batch_id), "conn": str(connector_id)},
    )
    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    snapshot_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=True)
    unsealed_id = _make_snapshot(seeded, "HQ", cutoff, batch_id, sealed=False)
    other_snapshot_id = _make_snapshot(seeded, "OTHER", cutoff, batch_id, sealed=True)

    def insert_risk(
        *,
        org_code: str = "HQ",
        owner_key: str | None = None,
        level: int = 2,
        state: str = "open",
        fingerprint: str,
        detected_at: datetime,
        claimed_at: datetime | None = None,
        closed_at: datetime | None = None,
        conclusion: str | None = None,
    ) -> uuid.UUID:
        risk_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.risk
              (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at,
               claimed_at, closed_at, state, conclusion)
            VALUES (:t, :id, :org, :owner, :fp, :level, :detected,
                    :claimed, :closed, :state, :conclusion)
            """,
            {
                "t": t,
                "id": str(risk_id),
                "org": str(seeded.orgs[org_code]),
                "owner": str(seeded.people[owner_key]) if owner_key else None,
                "fp": fingerprint,
                "level": level,
                "detected": detected_at,
                "claimed": claimed_at,
                "closed": closed_at,
                "state": state,
                "conclusion": conclusion,
            },
        )
        return risk_id

    def insert_task(
        risk_id: uuid.UUID,
        *,
        owner_key: str | None = None,
        due_at: datetime,
        state: str = "open",
        reason: str | None = None,
    ) -> uuid.UUID:
        task_id = uuid.uuid4()
        _run(
            seeded,
            """
            INSERT INTO risk.task
              (tenant_id, id, risk_id, owner_id, due_at, state, reason)
            VALUES (:t, :id, :risk, :owner, :due, :state, :reason)
            """,
            {
                "t": t,
                "id": str(task_id),
                "risk": str(risk_id),
                "owner": str(seeded.people[owner_key]) if owner_key else None,
                "due": due_at,
                "state": state,
                "reason": reason,
            },
        )
        return task_id

    r1 = insert_risk(
        owner_key="owner_a",
        level=3,
        state="open",
        fingerprint="fp-mcu-delay-HQ",
        detected_at=datetime(2026, 12, 15, 2, tzinfo=UTC),
    )
    task1 = insert_task(
        r1, owner_key="owner_a", due_at=datetime(2026, 12, 21, 10, tzinfo=UTC), state="open"
    )
    # level 4：无任务，按 SLA 15 分钟推导截止
    r2 = insert_risk(
        level=4,
        state="open",
        fingerprint="fp-port-strike-HQ",
        detected_at=datetime(2026, 12, 18, 0, tzinfo=UTC),
    )
    r3 = insert_risk(
        owner_key="owner_b",
        level=2,
        state="active",
        fingerprint="fp-stock-cover-HQ",
        detected_at=datetime(2026, 12, 10, 3, tzinfo=UTC),
        claimed_at=datetime(2026, 12, 10, 4, tzinfo=UTC),
    )
    task3 = insert_task(
        r3, owner_key="owner_b", due_at=datetime(2026, 12, 22, 8, tzinfo=UTC), state="open"
    )
    insert_task(
        r3, owner_key="owner_b", due_at=datetime(2026, 12, 11, 8, tzinfo=UTC), state="closed"
    )
    r4 = insert_risk(
        owner_key="owner_a",
        level=1,
        state="closed",
        fingerprint="fp-closed-false-positive",
        detected_at=datetime(2026, 12, 1, 1, tzinfo=UTC),
        closed_at=datetime(2026, 12, 5, 1, tzinfo=UTC),
        conclusion="误报：已排除",
    )
    insert_task(
        r4, owner_key="owner_a", due_at=datetime(2026, 12, 2, 1, tzinfo=UTC), state="closed"
    )
    r6 = insert_risk(
        level=3,
        state="open",
        fingerprint="=HYPERLINK(\"http://evil\",\"雪灾延迟\")",
        detected_at=datetime(2026, 12, 19, 0, tzinfo=UTC),
    )
    r5 = insert_risk(
        org_code="OTHER",
        owner_key="other_owner",
        level=4,
        state="open",
        fingerprint="fp-other-org",
        detected_at=datetime(2026, 12, 17, tzinfo=UTC),
    )
    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "risks": {"r1": r1, "r2": r2, "r3": r3, "r4": r4, "r5": r5, "r6": r6},
        "tasks": {"t1": task1, "t3": task3},
        "insert_risk": insert_risk,
        "insert_task": insert_task,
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
        "/api/risks" + query,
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


def test_risks_combined_filter_sort_pagination_org_and_validation(
    risk_env: dict[str, Any],
) -> None:
    seeded: Seeded = risk_env["seeded"]
    risks = risk_env["risks"]

    listed = _get(risk_env, account="viewer", params={"snapshot_id": str(risk_env["snapshot_id"])})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["snapshot_id"] == str(risk_env["snapshot_id"])
    ids = {item["id"] for item in body["items"]}
    assert ids == {str(risks[k]) for k in ("r1", "r2", "r3", "r4", "r6")}
    assert str(risks["r5"]) not in ids
    assert any(owner["identity_key"] == "owner_a" for owner in body["owners"])
    assert any(owner["identity_key"] == "owner_b" for owner in body["owners"])
    assert not any(owner["identity_key"] == "other_owner" for owner in body["owners"])

    rows = {item["id"]: item for item in body["items"]}
    r1 = rows[str(risks["r1"])]
    assert r1["state"] == "open"
    assert r1["level"] == 3
    assert r1["owner_id"] == str(seeded.people["owner_a"])
    assert r1["owner_key"] == "owner_a"
    assert r1["detected_at"] == "2026-12-15T02:00:00+00:00"
    assert r1["due_at"] == "2026-12-21T10:00:00+00:00"
    assert r1["task_count"] == 1
    assert r1["open_task_count"] == 1
    assert r1["latest_task_state"] == "open"
    assert r1["digest"].startswith("sha256:")
    r2 = rows[str(risks["r2"])]
    assert r2["due_at"] == "2026-12-18T00:15:00+00:00"  # 无任务按 4 级 SLA 15 分钟推导
    assert r2["task_count"] == 0
    r3 = rows[str(risks["r3"])]
    assert r3["task_count"] == 2
    assert r3["open_task_count"] == 1
    assert r3["latest_task_state"] == "closed"
    assert r3["due_at"] == "2026-12-22T08:00:00+00:00"  # 取未关闭任务的最早截止
    r4 = rows[str(risks["r4"])]
    assert r4["state"] == "closed"
    assert r4["closed_at"] == "2026-12-05T01:00:00+00:00"
    assert r4["conclusion"] == "误报：已排除"

    # 负责人 + 状态同时命中；等级、关键字筛选
    both = _get(
        risk_env,
        params={"owner_id": str(seeded.people["owner_a"]), "state": "open"},
    ).json()
    assert {item["id"] for item in both["items"]} == {str(risks["r1"])}
    closed = _get(risk_env, params={"state": "closed"}).json()
    assert {item["id"] for item in closed["items"]} == {str(risks["r4"])}
    level4 = _get(risk_env, params={"level": 4}).json()
    assert {item["id"] for item in level4["items"]} == {str(risks["r2"])}
    keyword = _get(risk_env, params={"keyword": "mcu"}).json()
    assert {item["id"] for item in keyword["items"]} == {str(risks["r1"])}
    keyword_owner = _get(risk_env, params={"keyword": "owner_a"}).json()
    assert {item["id"] for item in keyword_owner["items"]} == {str(risks["r1"]), str(risks["r4"])}
    keyword_conclusion = _get(risk_env, params={"keyword": "误报"}).json()
    assert {item["id"] for item in keyword_conclusion["items"]} == {str(risks["r4"])}
    keyword_snow = _get(risk_env, params={"keyword": "雪灾"}).json()
    assert {item["id"] for item in keyword_snow["items"]} == {str(risks["r6"])}
    no_match = _get(risk_env, params={"keyword": "完全不匹配"}).json()
    assert no_match["items"] == []

    # 排序稳定性：等级降序 + 截止日升序；截止日升序；检测时间倒序
    level_due = _get(risk_env, params={"sort": "level_due"}).json()["items"]
    order_level_due = [item["id"] for item in level_due]
    assert order_level_due == [
        str(risks["r2"]),
        str(risks["r6"]),
        str(risks["r1"]),
        str(risks["r3"]),
        str(risks["r4"]),
    ]
    for left, right in zip(level_due, level_due[1:], strict=False):
        assert left["level"] >= right["level"]
        if left["level"] == right["level"]:
            assert left["due_at"] <= right["due_at"]
    due_asc = _get(risk_env, params={"sort": "due_asc"}).json()["items"]
    assert [item["due_at"] for item in due_asc] == sorted(item["due_at"] for item in due_asc)
    detected_desc = _get(risk_env, params={"sort": "detected_desc"}).json()["items"]
    assert [item["detected_at"] for item in detected_desc] == sorted(
        (item["detected_at"] for item in detected_desc), reverse=True
    )
    detected_asc = _get(risk_env, params={"sort": "detected_asc"}).json()["items"]
    assert [item["detected_at"] for item in detected_asc] == sorted(
        item["detected_at"] for item in detected_asc
    )

    # 游标分页顺序稳定，不重不漏
    page1 = _get(risk_env, params={"limit": 2, "sort": "level_due"}).json()
    assert len(page1["items"]) == 2
    assert page1["next_cursor"]
    page2 = _get(
        risk_env,
        params={"limit": 2, "sort": "level_due", "cursor": page1["next_cursor"]},
    ).json()
    assert len(page2["items"]) == 2
    assert page2["next_cursor"]
    page3 = _get(
        risk_env,
        params={"limit": 2, "sort": "level_due", "cursor": page2["next_cursor"]},
    ).json()
    assert len(page3["items"]) == 1
    assert "next_cursor" not in page3
    paged_ids = [item["id"] for page in (page1, page2, page3) for item in page["items"]]
    assert paged_ids == order_level_due
    repeat_page1 = _get(risk_env, params={"limit": 2, "sort": "level_due"}).json()
    assert [item["id"] for item in repeat_page1["items"]] == [
        item["id"] for item in page1["items"]
    ]

    # 组织隔离与权限/参数错误
    other = _get(risk_env, account="other_operator", org_code="OTHER").json()
    assert {item["id"] for item in other["items"]} == {str(risks["r5"])}
    expected_problem(_get(risk_env, account="noperm"), 403, "DENIED")
    expected_problem(_get(risk_env, params={"id": str(uuid.uuid4())}), 404, "NOT_VISIBLE")
    expected_problem(_get(risk_env, params={"sort": "unknown"}), 400, "BAD_INPUT")
    expected_problem(_get(risk_env, params={"cursor": "bad"}), 400, "BAD_INPUT")
    expected_problem(_get(risk_env, params={"from_at": "2026-12-01T00:00:00"}), 400, "BAD_INPUT")
    expected_problem(
        _get(
            risk_env,
            params={
                "from_at": "2026-12-02T00:00:00+00:00",
                "to_at": "2026-12-01T00:00:00+00:00",
            },
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _get(risk_env, params={"snapshot_id": str(risk_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(risk_env, params={"snapshot_id": str(risk_env["other_snapshot_id"])}),
        404,
        "NOT_VISIBLE",
    )
    # 只读岗位可查看事件列表
    assert _get(risk_env, account="viewer").status_code == 200


def test_batch_assign_per_target_results_version_closed_and_idempotency(
    risk_env: dict[str, Any],
) -> None:
    seeded: Seeded = risk_env["seeded"]
    risks = risk_env["risks"]
    current = {
        item["id"]: item
        for item in _get(risk_env, account="operator").json()["items"]
    }
    r1 = current[str(risks["r1"])]
    r2 = current[str(risks["r2"])]
    r3 = current[str(risks["r3"])]
    r4 = current[str(risks["r4"])]
    unknown_id = uuid.uuid4()

    # 第二个操作者在批量指派期间关闭 R2（状态关闭且版本前进）
    closed_at = datetime.now(UTC)
    _run(
        seeded,
        """
        UPDATE risk.risk
        SET state = 'closed', closed_at = :closed, conclusion = '已由第二操作者关闭'
        WHERE tenant_id = :t AND id = :id
        """,
        {"closed": closed_at, "t": str(seeded.tenant_id), "id": str(risks["r2"])},
    )

    targets = [
        {"id": str(risks["r1"]), "expected_version": r1["row_ver"]},
        {"id": str(risks["r2"]), "expected_version": r2["row_ver"]},
        {"id": str(risks["r3"]), "expected_version": r3["row_ver"] + 5},
        {"id": str(risks["r4"]), "expected_version": r4["row_ver"]},
        {"id": str(unknown_id), "expected_version": 1},
        {"id": str(risks["r1"]), "expected_version": r1["row_ver"]},
    ]
    payload = {
        "targets": targets,
        "owner_id": str(seeded.people["owner_c"]),
        "reason": "按等级分派给财务复核",
    }
    expected_problem(_post(risk_env, "/api/risks/assign", payload, account="viewer"), 403, "DENIED")
    expected_problem(
        _post(risk_env, "/api/risks/assign", {**payload, "owner_id": str(uuid.uuid4())}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            risk_env,
            "/api/risks/assign",
            {**payload, "owner_id": str(seeded.people["inactive_owner"])},
        ),
        422,
        "RULE_FAILED",
    )
    no_key = call(
        "POST",
        "/api/risks/assign",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=payload,
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    key = f"assign-{uuid.uuid4().hex}"
    assigned = _post(risk_env, "/api/risks/assign", payload, key=key)
    assert assigned.status_code == 202, assigned.text
    job_id = assigned.json()["job_id"]
    job_resp = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    )
    assert job_resp.status_code == 200, job_resp.text
    result = job_resp.json()
    assert result["state"] == "partial"
    assert result["result_ids"] == [str(risks["r1"])]
    failures = {item["id"]: item for item in result["failures"]}
    assert len(result["failures"]) == 5
    assert set(failures) == {
        str(risks["r1"]),
        str(risks["r2"]),
        str(risks["r3"]),
        str(risks["r4"]),
        str(unknown_id),
    }
    assert failures[str(risks["r2"])]["code"] == "RULE_FAILED"
    assert "已关闭" in failures[str(risks["r2"])]["reason"]
    assert failures[str(risks["r4"])]["code"] == "RULE_FAILED"
    assert "已关闭" in failures[str(risks["r4"])]["reason"]
    assert failures[str(risks["r3"])]["code"] == "CONFLICT"
    assert "版本" in failures[str(risks["r3"])]["reason"]
    assert failures[str(unknown_id)]["code"] == "NOT_VISIBLE"
    assert any(item["code"] == "DUPLICATE_TARGET" for item in result["failures"])

    # 成功项：负责人/状态/认领时间/协同任务更新
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        updated = conn.execute(
            text(
                "SELECT owner_id, state, claimed_at, row_ver FROM risk.risk "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(risks["r1"])},
        ).one()
        assert updated[0] == seeded.people["owner_c"]
        assert updated[1] == "active"
        assert updated[2] is not None
        assert updated[3] == r1["row_ver"] + 1
        task = conn.execute(
            text(
                "SELECT owner_id, state FROM risk.task "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(risk_env["tasks"]["t1"])},
        ).one()
        assert task[0] == seeded.people["owner_c"]
        assert task[1] == "open"
        # 跳过项状态未被改写
        skipped = conn.execute(
            text(
                "SELECT owner_id, state FROM risk.risk "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": str(risks["r3"])},
        ).one()
        assert skipped[0] == seeded.people["owner_b"]
        assert skipped[1] == "active"

    # 幂等同键回放返回原任务，不重复改派；异载荷 409
    replay = _post(risk_env, "/api/risks/assign", payload, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    changed = _post(
        risk_env,
        "/api/risks/assign",
        {**payload, "reason": "修改原因"},
        key=key,
    )
    expected_problem(changed, 409, "CONFLICT")
    audit = seeded.audit_rows()
    assign_rows = [row for row in audit if row["operation"] == "risks.assign"]
    assert any(row["decision"] == "allow" for row in assign_rows)
    assert any(row["decision"] == "deny" and "已关闭" in row["reason"] for row in assign_rows)

    # 新事件无任务时创建协同任务；全部成功 -> 任务 succeeded
    fresh_owner_item = _get(risk_env, params={"id": str(risks["r6"])}).json()["items"][0]
    all_success = _post(
        risk_env,
        "/api/risks/assign",
        {
            "targets": [{"id": str(risks["r6"]), "expected_version": fresh_owner_item["row_ver"]}],
            "owner_id": str(seeded.people["owner_b"]),
            "reason": "单条指派成功",
        },
    )
    assert all_success.status_code == 202, all_success.text
    success_job = call(
        "GET",
        f"/api/jobs/{all_success.json()['job_id']}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    ).json()
    assert success_job["state"] == "succeeded"
    assert success_job["result_ids"] == [str(risks["r6"])]
    assert success_job["failures"] == []
    task_count = _run(
        seeded,
        "SELECT count(*) FROM risk.task WHERE tenant_id = :t AND risk_id = :id",
        {"t": str(seeded.tenant_id), "id": str(risks["r6"])},
    )
    assert task_count == 1
    # 全部失败 -> 任务 failed
    fail_job = _post(
        risk_env,
        "/api/risks/assign",
        {
            "targets": [{"id": str(risks["r4"]), "expected_version": 1}],
            "owner_id": str(seeded.people["owner_b"]),
            "reason": "已关闭不可指派",
        },
    )
    fail_result = call(
        "GET",
        f"/api/jobs/{fail_job.json()['job_id']}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    ).json()
    assert fail_result["state"] == "failed"
    assert fail_result["result_ids"] == []
    assert "error" in fail_result


def test_export_full_authorized_rows_snapshot_metadata_and_csv_safety(
    risk_env: dict[str, Any],
) -> None:
    seeded: Seeded = risk_env["seeded"]
    risks = risk_env["risks"]

    # 无导出权限
    expected_problem(
        _post(
            risk_env,
            "/api/risks/export",
            {"snapshot_id": str(risk_env["snapshot_id"]), "filters": {}},
            account="viewer",
        ),
        403,
        "DENIED",
    )
    # 无效快照/条件/幂等键
    expected_problem(
        _post(
            risk_env,
            "/api/risks/export",
            {"snapshot_id": str(risk_env["unsealed_snapshot_id"]), "filters": {}},
        ),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _post(
            risk_env,
            "/api/risks/export",
            {"snapshot_id": str(risk_env["other_snapshot_id"]), "filters": {}},
        ),
        404,
        "NOT_VISIBLE",
    )
    expected_problem(
        _post(
            risk_env,
            "/api/risks/export",
            {"snapshot_id": str(risk_env["snapshot_id"]), "filters": {"sort": "bad"}},
        ),
        400,
        "BAD_INPUT",
    )
    expected_problem(
        _post(
            risk_env,
            "/api/risks/export",
            {"snapshot_id": str(risk_env["snapshot_id"]), "filters": {"period": "bad"}},
        ),
        400,
        "BAD_INPUT",
    )
    no_key = call(
        "POST",
        "/api/risks/export",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body={"snapshot_id": str(risk_env["snapshot_id"]), "filters": {}},
    )
    expected_problem(no_key, 400, "BAD_INPUT")

    # 全量导出：HQ 全部 5 条（含已关闭），不含其他组织
    key = f"export-{uuid.uuid4().hex}"
    body = {
        "snapshot_id": str(risk_env["snapshot_id"]),
        "filters": {"sort": "level_due"},
    }
    exported = _post(risk_env, "/api/risks/export", body, key=key)
    assert exported.status_code == 202, exported.text
    job_id = exported.json()["job_id"]
    replay = _post(risk_env, "/api/risks/export", body, key=key)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    job = call(
        "GET",
        f"/api/jobs/{job_id}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    ).json()
    assert job["state"] == "succeeded"
    file_id = job["file_id"]
    store = LocalObjectStore()
    raw = store.get_bytes(file_id)
    assert raw is not None
    text_value = raw.decode("utf-8-sig")
    lines = text_value.splitlines()
    assert "snapshot_id," + str(risk_env["snapshot_id"]) in lines[0]
    assert lines[1].startswith("snapshot_cutoff,2026-12-20T12:00:00")
    assert lines[2].startswith("generated_at,")
    assert lines[4] == "row_count,5"
    header_index = lines.index(
        "id,row_ver,state,level,owner_id,owner_key,detected_at,due_at,fingerprint,"
        "task_count,open_task_count,latest_task_state,conclusion,digest"
    )
    data_lines = [line for line in lines[header_index + 1 :] if line]
    assert len(data_lines) == 5
    assert str(risks["r1"]) in text_value
    assert str(risks["r2"]) in text_value
    assert str(risks["r3"]) in text_value
    assert str(risks["r4"]) in text_value
    assert str(risks["r6"]) in text_value
    assert str(risks["r5"]) not in text_value
    # CSV 公式注入防护：以 = 开头的指纹导出时前置单引号
    assert "'=HYPERLINK" in text_value or "\"'=HYPERLINK" in text_value
    # 文件登记与导出审计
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
        assert file_meta[0] == "risk_export"
        assert file_meta[1] == seeded.orgs["HQ"]
    assert any(
        row["operation"] == "risks.export" and row["decision"] == "allow"
        for row in seeded.audit_rows()
    )
    # 按条件导出只包含命中行，且快照与条件写入文件头
    filtered = _post(
        risk_env,
        "/api/risks/export",
        {
            "snapshot_id": str(risk_env["snapshot_id"]),
            "filters": {
                "state": "open",
                "owner_id": str(seeded.people["owner_a"]),
                "keyword": "mcu",
            },
        },
    )
    assert filtered.status_code == 202, filtered.text
    filtered_job = call(
        "GET",
        f"/api/jobs/{filtered.json()['job_id']}",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
    ).json()
    filtered_raw = LocalObjectStore().get_bytes(filtered_job["file_id"])
    assert filtered_raw is not None
    filtered_text = filtered_raw.decode("utf-8-sig")
    assert "id,\n" not in filtered_text
    assert str(risks["r1"]) in filtered_text
    assert str(risks["r2"]) not in filtered_text
    assert str(risks["r5"]) not in filtered_text
    assert "row_count,1" in filtered_text
    assert "filters," in filtered_text
