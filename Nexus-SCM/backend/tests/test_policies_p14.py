"""P14 风险监控 / 预警规则测试。

覆盖：阈值/单位/方向/滞回条件校验；等于阈值按包含关系触发；连续命中归并只保留
一个主事件并追加证据；恢复后再次触发新建事件并关联前案；历史回放返回去重命中、
合并数与已裁定误报；发布生效、自动停止旧版、停用不再触发且旧事件可跟踪、回退启用；
版本冲突、权限、组织隔离与分页过滤。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.modules.gov.policies import scan_observation
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tests.test_identity_audit import Seeded, call, expected_problem


@pytest.fixture
def policy_env(app_database: Engine, api_runtime: None) -> dict[str, Any]:
    seeded = Seeded(engine=app_database, tenant_id=uuid.uuid4())
    seeded.create_org("HQ")
    seeded.create_org("OTHER")
    for person in ("operator", "viewer", "noperm", "owner", "other"):
        seeded.create_person(person)
    all_policy_actions = [
        "policies.read",
        "policies.draft",
        "policies.replay",
        "policies.publish",
        "policies.disable",
    ]
    seeded.grant("operator", "HQ", "risk_admin", all_policy_actions, ["*"])
    seeded.grant("viewer", "HQ", "risk_viewer", ["policies.read"], ["*"])
    seeded.grant("noperm", "HQ", "guest", ["session.read"], ["*"])
    seeded.grant("other", "OTHER", "other_admin", all_policy_actions, ["*"])
    t = str(seeded.tenant_id)
    hq = str(seeded.orgs["HQ"])
    now = datetime.now(UTC)
    connector_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": t},
        )
        conn.execute(
            text(
                """
                INSERT INTO gov.connector
                  (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
                VALUES (:t, :id, :org, 'ERP', 'policy-batch', 'vault://demo/erp', 'daily', 0)
                """
            ),
            {"t": t, "id": str(connector_id), "org": hq},
        )
        conn.execute(
            text(
                """
                INSERT INTO gov.batch
                  (tenant_id, id, connector_id, checksum, from_seq, to_seq, expected, actual, state)
                VALUES (:t, :id, :conn, 'chk-policy', 1, 10, 10, 10, 'ready')
                """
            ),
            {"t": t, "id": str(batch_id), "conn": str(connector_id)},
        )

    def make_snapshot(org_code: str, cutoff: datetime, *, sealed: bool) -> uuid.UUID:
        snapshot_id = uuid.uuid4()
        with seeded.engine.begin() as conn:
            conn.execute(
                text("SELECT set_config('app.tenant_id', :tenant, true)"),
                {"tenant": t},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO gov.snapshot
                      (tenant_id, id, org_id, cutoff, definition, manifest, archive, state)
                    VALUES (:t, :id, :org, :cutoff, 'v1', :manifest, :archive, 'building')
                    """
                ),
                {
                    "t": t,
                    "id": str(snapshot_id),
                    "org": str(seeded.orgs[org_code]),
                    "cutoff": cutoff,
                    "manifest": f"manifest-policy-{snapshot_id.hex[:6]}",
                    "archive": f"archive-policy-{snapshot_id.hex[:6]}",
                },
            )
            if sealed:
                conn.execute(
                    text(
                        """
                        INSERT INTO plan.member
                          (tenant_id, snapshot_id, batch_id, from_seq, to_seq, rev)
                        VALUES (:t, :snap, :batch, 1, 10, 'v1')
                        """
                    ),
                    {"t": t, "snap": str(snapshot_id), "batch": str(batch_id)},
                )
                conn.execute(
                    text(
                        "UPDATE gov.snapshot SET state = 'sealed' "
                        "WHERE tenant_id = :t AND id = :id"
                    ),
                    {"t": t, "id": str(snapshot_id)},
                )
        return snapshot_id

    cutoff = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    snapshot_id = make_snapshot("HQ", cutoff, sealed=True)
    unsealed_id = make_snapshot("HQ", cutoff, sealed=False)
    other_snapshot_id = make_snapshot("OTHER", cutoff, sealed=True)
    return {
        "seeded": seeded,
        "snapshot_id": snapshot_id,
        "unsealed_snapshot_id": unsealed_id,
        "other_snapshot_id": other_snapshot_id,
        "cutoff": cutoff,
        "now": now,
    }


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


def _get(
    env: dict[str, Any],
    path: str = "/api/policies",
    *,
    account: str = "operator",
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
        path + query,
        token=seeded.token(account, org_codes=[org_code]),
        org_id=seeded.orgs[org_code],
    )


def _draft(
    env: dict[str, Any],
    *,
    family: str,
    threshold: str,
    recovery: str,
    unit: str = "天",
    window_sec: int = 3600,
    direction: str = "upper",
    include_equal: bool = True,
    recovery_include_equal: bool = True,
    level: int = 3,
    owner_id: uuid.UUID | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "family": family,
        "threshold": threshold,
        "recovery": recovery,
        "window_sec": window_sec,
        "unit": unit,
        "direction": direction,
        "include_equal": include_equal,
        "recovery_include_equal": recovery_include_equal,
        "level": level,
    }
    if owner_id is not None:
        body["owner_id"] = str(owner_id)
    return _post(env, "/api/policies/draft", body)


def _insert_metric_scan(
    env: dict[str, Any],
    *,
    family: str,
    subject: str,
    observed_at: datetime,
    value: str | None,
    unit: str = "天",
    external: str | None = None,
    org_code: str = "HQ",
    raw_evidence: str | None = None,
) -> uuid.UUID:
    seeded: Seeded = env["seeded"]
    t = str(seeded.tenant_id)
    import json

    if raw_evidence is not None:
        evidence = raw_evidence
    else:
        payload: dict[str, Any] = {
            "family": family,
            "unit": unit,
            "org_id": str(seeded.orgs[org_code]),
        }
        if value is not None:
            payload["value"] = value
        evidence = json.dumps(payload, ensure_ascii=False)
    ext = external or f"scan-{uuid.uuid4()}"
    with seeded.engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": t})
        return conn.execute(
            text(
                """
                INSERT INTO risk.signal
                  (tenant_id, origin, external, subject, observed_at, evidence)
                VALUES (:t, 'metric_scan', :ext, :subject, :observed_at, :evidence)
                RETURNING id
                """
            ),
            {
                "t": t,
                "ext": ext,
                "subject": subject,
                "observed_at": observed_at,
                "evidence": evidence,
            },
        ).scalar_one()


def _policy_by_id(env: dict[str, Any], policy_id: str) -> dict[str, Any]:
    seeded: Seeded = env["seeded"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        row = conn.execute(
            text(
                "SELECT thresholds, row_ver, valid_from, valid_to FROM risk.policy "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": str(seeded.tenant_id), "id": policy_id},
        ).mappings().one()
    return dict(row)


def _tenant_session(env: dict[str, Any], statements: list[tuple[str, dict[str, Any]]]) -> None:
    seeded: Seeded = env["seeded"]
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        for sql, params in statements:
            conn.execute(text(sql), params)


def test_draft_validation_idempotency_and_listing(policy_env: dict[str, Any]) -> None:
    seeded: Seeded = policy_env["seeded"]
    owner_id = seeded.people["owner"]

    # 合法草稿：下限规则，恢复值必须大于阈值
    created = _draft(
        policy_env,
        family="库存覆盖天数",
        threshold="4",
        recovery="5",
        unit="天",
        window_sec=3600,
        direction="lower",
        include_equal=True,
        recovery_include_equal=True,
        level=3,
        owner_id=owner_id,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["state"] == "draft"
    assert body["row_ver"] == 1
    policy_id = body["id"]

    # 幂等同键同文回放；异文 409
    key = f"draft-{uuid.uuid4().hex}"
    payload = {
        "family": "库存覆盖天数",
        "threshold": "4",
        "recovery": "5",
        "window_sec": 3600,
        "unit": "天",
        "direction": "lower",
        "include_equal": True,
        "recovery_include_equal": True,
        "level": 3,
    }
    first = _post(policy_env, "/api/policies/draft", payload, key=key)
    same = _post(policy_env, "/api/policies/draft", payload, key=key)
    assert first.status_code == 201 and same.status_code == 201
    assert first.json()["id"] == same.json()["id"]
    changed = _post(policy_env, "/api/policies/draft", {**payload, "threshold": "5"}, key=key)
    expected_problem(changed, 409, "CONFLICT")
    next_rev = first.json()
    # 新版本 rev 递增
    assert next_rev["id"] != policy_id

    # 滞回条件、单位、等级、方向校验
    invalid_cases = [
        ({"direction": "upper", "threshold": "10", "recovery": "10"}, 422, "RULE_FAILED"),
        ({"direction": "upper", "threshold": "10", "recovery": "12"}, 422, "RULE_FAILED"),
        ({"direction": "lower", "threshold": "5", "recovery": "4"}, 422, "RULE_FAILED"),
        ({"direction": "lower", "threshold": "5", "recovery": "5"}, 422, "RULE_FAILED"),
        ({"unit": "   "}, 422, "RULE_FAILED"),
        ({"level": 5}, 400, "BAD_INPUT"),
        ({"window_sec": 0}, 400, "BAD_INPUT"),
        ({"threshold": "NaN"}, 400, "BAD_INPUT"),
    ]
    for override, status, code in invalid_cases:
        body_case = {**payload, **override}
        response = _post(policy_env, "/api/policies/draft", body_case)
        expected_problem(response, status, code)
    bad_owner = _draft(
        policy_env,
        family="负责人校验",
        threshold="10",
        recovery="8",
        owner_id=uuid.uuid4(),
    )
    expected_problem(bad_owner, 422, "RULE_FAILED")

    # 缺少幂等键与无权限
    no_key = call(
        "POST",
        "/api/policies/draft",
        token=seeded.token("operator", org_codes=["HQ"]),
        org_id=seeded.orgs["HQ"],
        json_body=payload,
    )
    expected_problem(no_key, 400, "BAD_INPUT")
    forbidden = _post(policy_env, "/api/policies/draft", payload, account="viewer")
    expected_problem(forbidden, 403, "DENIED")

    # 查询列表与详情字段
    listed = _get(policy_env, params={"id": policy_id, "snapshot_id": str(policy_env["snapshot_id"])})
    assert listed.status_code == 200, listed.text
    page = listed.json()
    assert page["snapshot_id"] == str(policy_env["snapshot_id"])
    assert len(page["items"]) == 1
    item = page["items"][0]
    assert item["family"] == "库存覆盖天数"
    assert item["threshold"] == "4"
    assert item["recovery"] == "5"
    assert item["unit"] == "天"
    assert item["direction"] == "lower"
    assert item["include_equal"] is True
    assert item["recovery_include_equal"] is True
    assert item["level"] == 3
    assert item["owner_id"] == str(owner_id)
    assert item["state"] == "draft"
    assert item["digest"].startswith("sha256:")
    assert [h["transition"] for h in item["history"]] == ["draft"]

    # 其他组织不可见；只读岗位可查看；无权限 403
    other = _get(policy_env, params={"id": policy_id}, account="other", org_code="OTHER")
    assert other.status_code == 200
    assert other.json()["items"] == []
    viewer = _get(policy_env, params={"id": policy_id}, account="viewer")
    assert viewer.status_code == 200
    assert len(viewer.json()["items"]) == 1
    expected_problem(_get(policy_env, account="noperm"), 403, "DENIED")
    expected_problem(_get(policy_env, params={"state": "unknown"}), 400, "BAD_INPUT")
    expected_problem(
        _get(policy_env, params={"snapshot_id": str(policy_env["unsealed_snapshot_id"])}),
        422,
        "RULE_FAILED",
    )
    expected_problem(
        _get(
            policy_env,
            params={"from_at": "2026-12-01T00:00:00", "to_at": "2026-12-02T00:00:00+00:00"},
        ),
        400,
        "BAD_INPUT",
    )


def test_replay_equality_merging_recovery_and_false_positives(policy_env: dict[str, Any]) -> None:
    cutoff: datetime = policy_env["cutoff"]
    ref = cutoff - timedelta(minutes=60)
    created = _draft(
        policy_env,
        family="库存覆盖天数",
        threshold="4",
        recovery="5",
        unit="天",
        window_sec=3600,
        direction="lower",
        include_equal=True,
        recovery_include_equal=True,
        level=3,
    )
    assert created.status_code == 201, created.text
    policy = created.json()
    policy_id = policy["id"]

    # S1：4、3、4 连续三次命中（等于阈值 4 命中），随后 5 恢复，再次 4 新建区间
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=10), value="4")
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=15), value="3")
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=20), value="4")
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=25), value="5")
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=30), value="4")
    # S2：4.5 处于滞回区不触发，随后 4 触发一次
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S2", observed_at=ref + timedelta(minutes=12), value="4.5")
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S2", observed_at=ref + timedelta(minutes=18), value="4")
    # 其他规则族/组织观测不应计入
    _insert_metric_scan(policy_env, family="其他族", subject="S1", observed_at=ref + timedelta(minutes=11), value="1")
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=12), value="1", org_code="OTHER")
    # 非法/缺失数值观测计数但不当作 0
    _insert_metric_scan(policy_env, family="库存覆盖天数", subject="S1", observed_at=ref + timedelta(minutes=35), value=None)
    # 已裁定误报：同族旧信号关联已关闭且结论含误报
    fp_id = uuid.uuid4()
    fp_signal_id = uuid.uuid4()
    _tenant_session(
        policy_env,
        [
            (
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, fingerprint, level, detected_at, closed_at, state, conclusion)
                VALUES (:t, :id, :org, 'fp-policy-p14', 2, :detected, :closed, 'closed', '误报：已排除')
                """,
                {
                    "t": str(policy_env["seeded"].tenant_id),
                    "id": str(fp_id),
                    "org": str(policy_env["seeded"].orgs["HQ"]),
                    "detected": ref + timedelta(minutes=15),
                    "closed": ref + timedelta(minutes=40),
                },
            ),
            (
                """
                INSERT INTO risk.signal
                  (tenant_id, id, policy_id, risk_id, origin, external, subject, observed_at, evidence)
                VALUES (:t, :id, :policy, :risk, 'rule_event', 'fp-p14-signal', 'FP', :observed, 'fp')
                """,
                {
                    "t": str(policy_env["seeded"].tenant_id),
                    "id": str(fp_signal_id),
                    "policy": policy_id,
                    "risk": str(fp_id),
                    "observed": ref + timedelta(minutes=15),
                },
            ),
        ],
    )
    with policy_env["seeded"].engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(policy_env["seeded"].tenant_id)},
        )
        risk_count_before = conn.execute(
            text("SELECT count(*) FROM risk.risk WHERE tenant_id = :t"),
            {"t": str(policy_env["seeded"].tenant_id)},
        ).scalar_one()

    replayed = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": policy_id,
            "expected_version": policy["row_ver"],
            "snapshot_id": str(policy_env["snapshot_id"]),
        },
    )
    assert replayed.status_code == 202, replayed.text
    replay_body = replayed.json()
    assert replay_body["state"] == "queued"
    job_id = replay_body["job_id"]

    current = _policy_by_id(policy_env, policy_id)
    summary = current["thresholds"]["replay"]
    assert summary["job_id"] == job_id
    assert summary["snapshot_id"] == str(policy_env["snapshot_id"])
    assert summary["observations"] == 7
    assert summary["invalid_observations"] == 1
    # S1 两个区间 + S2 一个区间 = 3 条去重主事件；触发观测 5 次；合并连续命中 2 次
    assert summary["hits"] == 3
    assert summary["trigger_hits"] == 5
    assert summary["merged_hits"] == 2
    assert summary["recovered_intervals"] == 1
    assert summary["false_positives"] == 1
    assert summary["false_positive_risks"][0]["risk_id"] == str(fp_id)
    events = summary["events"]
    s1_events = [event for event in events if event["subject"] == "S1"]
    assert len(s1_events) == 2
    assert s1_events[0]["trigger_hits"] == 3
    assert s1_events[0]["merged_hits"] == 2
    assert s1_events[0]["recovered_at"] is not None
    assert s1_events[1]["previous_event_index"] == s1_events[0]["index"]
    assert summary["digest"].startswith("sha256:")

    # 回放只读：不新增风险事件
    with policy_env["seeded"].engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(policy_env["seeded"].tenant_id)},
        )
        risk_count_after = conn.execute(
            text("SELECT count(*) FROM risk.risk WHERE tenant_id = :t"),
            {"t": str(policy_env["seeded"].tenant_id)},
        ).scalar_one()
    assert risk_count_after == risk_count_before
    job_row = _get(policy_env, path=f"/api/jobs/{job_id}", account="operator")
    # 当前岗位无 jobs.read 时 403；改为直接查库确认任务成功
    assert job_row.status_code in (200, 403)
    with policy_env["seeded"].engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(policy_env["seeded"].tenant_id)},
        )
        job_state = conn.execute(
            text("SELECT state FROM gov.job WHERE tenant_id = :t AND id = :id"),
            {"t": str(policy_env["seeded"].tenant_id), "id": job_id},
        ).scalar_one()
    assert job_state == "succeeded"

    # 回放后 GET 返回摘要；旧版本回放 409；未封存/跨组织快照 422/404
    listed = _get(policy_env, params={"id": policy_id})
    item = listed.json()["items"][0]
    assert item["replay"]["hits"] == 3
    assert item["row_ver"] == policy["row_ver"] + 1
    stale = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": policy_id,
            "expected_version": policy["row_ver"],
            "snapshot_id": str(policy_env["snapshot_id"]),
        },
    )
    expected_problem(stale, 409, "CONFLICT")
    unsealed = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": policy_id,
            "expected_version": item["row_ver"],
            "snapshot_id": str(policy_env["unsealed_snapshot_id"]),
        },
    )
    expected_problem(unsealed, 422, "RULE_FAILED")
    other_snap = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": policy_id,
            "expected_version": item["row_ver"],
            "snapshot_id": str(policy_env["other_snapshot_id"]),
        },
    )
    expected_problem(other_snap, 404, "NOT_VISIBLE")


def test_replay_strict_equality_and_hysteresis_upper(policy_env: dict[str, Any]) -> None:
    cutoff: datetime = policy_env["cutoff"]
    ref = cutoff - timedelta(minutes=60)
    strict = _draft(
        policy_env,
        family="延期天数严格",
        threshold="10",
        recovery="8",
        unit="天",
        window_sec=3600,
        direction="upper",
        include_equal=False,
        recovery_include_equal=False,
        level=4,
    )
    assert strict.status_code == 201, strict.text
    policy = strict.json()
    # 10 等于阈值不触发；10.5 触发；8 等于恢复值不恢复；9 滞回保持；7.9 恢复；10.1 新事件
    for index, value in enumerate(["10", "10.5", "8", "9", "7.9", "10.1"]):
        _insert_metric_scan(
            policy_env,
            family="延期天数严格",
            subject="U1",
            observed_at=ref + timedelta(minutes=5 * index + 1),
            value=value,
            unit="天",
        )
    replayed = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": policy["id"],
            "expected_version": policy["row_ver"],
            "snapshot_id": str(policy_env["snapshot_id"]),
        },
    )
    assert replayed.status_code == 202, replayed.text
    summary = _policy_by_id(policy_env, policy["id"])["thresholds"]["replay"]
    assert summary["trigger_hits"] == 2
    assert summary["hits"] == 2
    assert summary["merged_hits"] == 0
    assert summary["recovered_intervals"] == 1
    assert summary["events"][1]["previous_event_index"] == 1

    # 对照：include_equal=true 时恰好等于阈值触发
    inclusive = _draft(
        policy_env,
        family="延期天数包含",
        threshold="10",
        recovery="8",
        unit="天",
        window_sec=3600,
        direction="upper",
        include_equal=True,
        recovery_include_equal=True,
    )
    inclusive_policy = inclusive.json()
    _insert_metric_scan(
        policy_env,
        family="延期天数包含",
        subject="U1",
        observed_at=ref + timedelta(minutes=5),
        value="10",
    )
    response = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": inclusive_policy["id"],
            "expected_version": inclusive_policy["row_ver"],
            "snapshot_id": str(policy_env["snapshot_id"]),
        },
    )
    assert response.status_code == 202, response.text
    summary2 = _policy_by_id(policy_env, inclusive_policy["id"])["thresholds"]["replay"]
    assert summary2["hits"] == 1
    assert summary2["trigger_hits"] == 1


def test_publish_supersede_disable_rollback_and_scan_merging(policy_env: dict[str, Any]) -> None:
    seeded: Seeded = policy_env["seeded"]
    now: datetime = policy_env["now"]
    owner_id = seeded.people["owner"]
    created = _draft(
        policy_env,
        family="库存预警",
        threshold="4",
        recovery="5",
        unit="天",
        window_sec=3600,
        direction="lower",
        include_equal=True,
        level=3,
        owner_id=owner_id,
    )
    assert created.status_code == 201, created.text
    policy = created.json()
    policy_id = policy["id"]

    # 发布前必须完成历史回放（试算去重命中与误报）
    no_replay = _post(
        policy_env,
        "/api/policies/publish",
        {
            "id": policy_id,
            "expected_version": policy["row_ver"],
            "valid_from": (now - timedelta(minutes=10)).isoformat(),
        },
    )
    expected_problem(no_replay, 422, "RULE_FAILED")
    replay_for_publish = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": policy_id,
            "expected_version": policy["row_ver"],
            "snapshot_id": str(policy_env["snapshot_id"]),
        },
    )
    assert replay_for_publish.status_code == 202, replay_for_publish.text
    policy["row_ver"] = _policy_by_id(policy_env, policy_id)["row_ver"]

    publish_vf = now - timedelta(minutes=10)
    published = _post(
        policy_env,
        "/api/policies/publish",
        {"id": policy_id, "expected_version": policy["row_ver"], "valid_from": publish_vf.isoformat()},
    )
    assert published.status_code == 200, published.text
    assert published.json()["state"] == "active"
    version = published.json()["row_ver"]
    # 旧版/重复发布与版本冲突
    expected_problem(
        _post(
            policy_env,
            "/api/policies/publish",
            {"id": policy_id, "expected_version": version, "valid_from": publish_vf.isoformat()},
        ),
        409,
        "CONFLICT",
    )
    expected_problem(
        _post(
            policy_env,
            "/api/policies/publish",
            {"id": policy_id, "expected_version": version - 1, "valid_from": publish_vf.isoformat()},
        ),
        409,
        "CONFLICT",
    )
    naive = _post(
        policy_env,
        "/api/policies/publish",
        {"id": policy_id, "expected_version": version, "valid_from": "2026-12-20T10:00:00"},
    )
    expected_problem(naive, 400, "BAD_INPUT")

    # 连续扫描三次：命中阈值（包含等于）只创建一个主事件并追加证据
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            first = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-1",
                observed_at=now - timedelta(minutes=5),
                value="4",
                unit="天",
                external="scan-1",
                actor_id=seeded.people["operator"],
            )
            assert first["created"] is True and first["triggered"] is True
            risk_id = first["risk_id"]
            for index, offset in enumerate((4, 3), start=2):
                repeat = scan_observation(
                    session,
                    tenant_id=seeded.tenant_id,
                    org_id=seeded.orgs["HQ"],
                    family="库存预警",
                    subject="MAT-1",
                    observed_at=now - timedelta(minutes=offset),
                    value="3",
                    unit="天",
                    external=f"scan-{index}",
                    actor_id=seeded.people["operator"],
                )
                assert repeat["triggered"] is True
                assert repeat["created"] is False
                assert repeat["risk_id"] == risk_id
            # 滞回区 4.5 不触发也不恢复
            hysteresis = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-1",
                observed_at=now - timedelta(minutes=2),
                value="4.5",
                unit="天",
                external="scan-hyst",
                actor_id=seeded.people["operator"],
            )
            assert hysteresis["triggered"] is False
            assert hysteresis["recovered"] is False
            assert hysteresis["in_hysteresis"] is True
            # 恢复值 5（包含等于）恢复
            recovered = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-1",
                observed_at=now - timedelta(minutes=1),
                value="5",
                unit="天",
                external="scan-recover",
                actor_id=seeded.people["operator"],
            )
            assert recovered["recovered"] is True
            assert recovered["risk_id"] == risk_id
            # 恢复后再次触发新建事件并关联前案
            second_risk = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-1",
                observed_at=now,
                value="4",
                unit="天",
                external="scan-new",
                actor_id=seeded.people["operator"],
            )
            assert second_risk["created"] is True
            assert second_risk["risk_id"] != risk_id
            assert second_risk["previous_risk_id"] == risk_id
            session.flush()
        finally:
            session.close()

    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        risks = conn.execute(
            text(
                "SELECT id, level, owner_id, state, fingerprint FROM risk.risk "
                "WHERE tenant_id = :t AND org_id = :org ORDER BY detected_at, id"
            ),
            {"t": str(seeded.tenant_id), "org": str(seeded.orgs["HQ"])},
        ).all()
        assert len(risks) == 2
        assert all(row[1] == 3 and row[2] == owner_id and row[3] == "open" for row in risks)
        linked_signals = conn.execute(
            text(
                "SELECT count(*) FROM risk.signal WHERE tenant_id = :t AND risk_id = :risk "
                "AND origin = 'metric_scan'"
            ),
            {"t": str(seeded.tenant_id), "risk": str(risk_id)},
        ).scalar_one()
        assert linked_signals == 5  # 3 次触发 + 1 次滞回观测 + 1 次恢复观测（policy_recovery 另计）
        recovery_count = conn.execute(
            text(
                "SELECT count(*) FROM risk.signal WHERE tenant_id = :t AND risk_id = :risk "
                "AND origin = 'policy_recovery'"
            ),
            {"t": str(seeded.tenant_id), "risk": str(risk_id)},
        ).scalar_one()
        assert recovery_count == 1
        link_evidence = conn.execute(
            text(
                "SELECT evidence FROM risk.signal WHERE tenant_id = :t AND risk_id = :risk "
                "AND origin = 'policy_event'"
            ),
            {"t": str(seeded.tenant_id), "risk": second_risk["risk_id"]},
        ).scalar_one()
        import json

        link_payload = json.loads(link_evidence)
        assert link_payload["previous_risk_id"] == risk_id
        assert link_payload["value"] == "4"

    # 新版本发布：自动停止旧版本，生效时间必须晚于现行生效版本
    rev2 = _draft(
        policy_env,
        family="库存预警",
        threshold="10",
        recovery="8",
        unit="天",
        window_sec=3600,
        direction="upper",
        include_equal=False,
        level=4,
    )
    assert rev2.status_code == 201
    rev2_body = rev2.json()
    replay_rev2 = _post(
        policy_env,
        "/api/policies/replay",
        {
            "id": rev2_body["id"],
            "expected_version": rev2_body["row_ver"],
            "snapshot_id": str(policy_env["snapshot_id"]),
        },
    )
    assert replay_rev2.status_code == 202, replay_rev2.text
    rev2_body["row_ver"] = _policy_by_id(policy_env, rev2_body["id"])["row_ver"]
    publish_vf2 = now - timedelta(minutes=2)
    published2 = _post(
        policy_env,
        "/api/policies/publish",
        {
            "id": rev2_body["id"],
            "expected_version": rev2_body["row_ver"],
            "valid_from": publish_vf2.isoformat(),
        },
    )
    assert published2.status_code == 200, published2.text
    assert published2.json()["state"] == "active"
    old_after = _policy_by_id(policy_env, policy_id)
    assert old_after["thresholds"]["state"] == "disabled"
    assert old_after["valid_to"] == publish_vf2
    old_history = _get(policy_env, params={"id": policy_id}).json()["items"][0]["history"]
    assert [h["transition"] for h in old_history] == ["draft", "approve", "disable"]
    assert "自动停止" in old_history[-1]["reason"]

    # 旧版 disabled 可回退启用（rollback 记录）；但先验证生效时间不能早于当前生效版本
    invalid_early = _post(
        policy_env,
        "/api/policies/publish",
        {
            "id": policy_id,
            "expected_version": _policy_by_id(policy_env, policy_id)["row_ver"],
            "valid_from": (publish_vf2 - timedelta(minutes=1)).isoformat(),
        },
    )
    expected_problem(invalid_early, 422, "RULE_FAILED")

    # 新版本扫描生效（上限严格大于 10 才触发）
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        session = Session(bind=conn)
        try:
            no_trigger = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-2",
                observed_at=now - timedelta(minutes=1),
                value="10",
                unit="天",
                external="scan-rev2-eq",
            )
            assert no_trigger["triggered"] is False
            assert no_trigger["policy_id"] == rev2_body["id"]
            triggered = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-2",
                observed_at=now - timedelta(seconds=30),
                value="11",
                unit="天",
                external="scan-rev2-hit",
            )
            assert triggered["created"] is True
            assert triggered["policy_id"] == rev2_body["id"]
            session.flush()
        finally:
            session.close()

    # 停用：不产生新事件，原事件仍可跟踪
    rev2_version = _policy_by_id(policy_env, rev2_body["id"])["row_ver"]
    disabled = _post(
        policy_env,
        "/api/policies/disable",
        {
            "id": rev2_body["id"],
            "expected_version": rev2_version,
            "reason": "规则维护窗口紧急停用",
        },
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["state"] == "disabled"
    with seeded.engine.begin() as conn:
        conn.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(seeded.tenant_id)},
        )
        risk_count = conn.execute(
            text("SELECT count(*) FROM risk.risk WHERE tenant_id = :t"),
            {"t": str(seeded.tenant_id)},
        ).scalar_one()
        session = Session(bind=conn)
        try:
            inactive = scan_observation(
                session,
                tenant_id=seeded.tenant_id,
                org_id=seeded.orgs["HQ"],
                family="库存预警",
                subject="MAT-2",
                observed_at=datetime.now(UTC) + timedelta(seconds=10),
                value="99",
                unit="天",
                external="scan-after-disable",
            )
            assert inactive["triggered"] is False
            assert inactive["policy_id"] is None
            assert inactive["reason"] == "no_active_policy"
            session.flush()
        finally:
            session.close()
        risk_count_after = conn.execute(
            text("SELECT count(*) FROM risk.risk WHERE tenant_id = :t"),
            {"t": str(seeded.tenant_id)},
        ).scalar_one()
        assert risk_count_after == risk_count
        assert conn.execute(
            text("SELECT state FROM risk.risk WHERE tenant_id = :t AND id = :id"),
            {"t": str(seeded.tenant_id), "id": triggered["risk_id"]},
        ).scalar_one() == "open"

    # 回退启用旧版本：merge valid_from 必须在当前生效/已停用后，记录 rollback 历史
    old_current = _policy_by_id(policy_env, policy_id)
    rollback_vf = datetime.now(UTC) + timedelta(minutes=1)
    rolled = _post(
        policy_env,
        "/api/policies/publish",
        {
            "id": policy_id,
            "expected_version": old_current["row_ver"],
            "valid_from": rollback_vf.isoformat(),
        },
    )
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["state"] == "active"
    rolled_history = _get(policy_env, params={"id": policy_id}).json()["items"][0]["history"]
    assert rolled_history[-1]["transition"] == "rollback"
    assert "回退启用" in rolled_history[-1]["reason"]

    # 过滤与分页
    active_only = _get(policy_env, params={"family": "库存预警", "state": "active"}).json()
    assert len(active_only["items"]) == 1
    assert active_only["items"][0]["id"] == policy_id
    page1 = _get(policy_env, params={"limit": 1})
    assert len(page1.json()["items"]) == 1
    assert page1.json()["next_cursor"]
    page2 = _get(policy_env, params={"limit": 1, "cursor": page1.json()["next_cursor"]})
    assert len(page2.json()["items"]) == 1
    assert page2.json()["items"][0]["id"] != page1.json()["items"][0]["id"]
