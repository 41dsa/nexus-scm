"""写入本地演示数据。

只用于隔离的本地库。脚本拒绝在未显式确认时写入非测试库。
数据全部为模拟数据，不含任何真实企业信息。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.tenant import create_db_engine  # noqa: E402
from app.modules.gov import seed as demo  # noqa: E402

ALLOWED_DB_MARKERS = ("nexus_scm_test", "nexus_scm", "nexus_scm_demo")


def _assert_safe_database(database_url: str) -> str:
    name = database_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if not any(marker in name for marker in ALLOWED_DB_MARKERS):
        raise SystemExit(
            f"拒绝写入数据库 {name}：只允许 {ALLOWED_DB_MARKERS} 之一。"
            " 如需其他库请显式设置 NEXUS_ALLOW_SEED=1。"
        )
    if name == "nexus_scm" and os.environ.get("NEXUS_ALLOW_SEED") != "1":
        raise SystemExit(
            f"数据库 {name} 是业务库名，需显式设置 NEXUS_ALLOW_SEED=1 才能写入。"
        )
    return name


def seed_data(engine) -> None:
    """写入演示用组织、人员、授权与基础业务对象。"""
    now = datetime.now(UTC)
    valid_from = now - timedelta(days=30)

    with engine.connect() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, false)"), {"t": str(demo.TENANT_ID)})
        conn.execute(
            text(
                """
                INSERT INTO gov.org (tenant_id, id, legal_no, code, zone, valid_from)
                VALUES (:t, :id, '91310000DEMO0001', 'ROOT', 'Asia/Shanghai', :vf)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {"t": str(demo.TENANT_ID), "id": str(demo.ORG_ROOT), "vf": valid_from},
        )
        for org_id, legal_no, code, parent in (
            (demo.ORG_HUADONG, "91310000DEMO0002", "EAST-CN", demo.ORG_ROOT),
            (demo.ORG_HUABEI, "91310000DEMO0003", "NORTH-CN", demo.ORG_ROOT),
            (demo.ORG_SHANGHAI, "91310000DEMO0004", "SH-WH", demo.ORG_HUADONG),
        ):
            conn.execute(
                text(
                    """
                    INSERT INTO gov.org (tenant_id, id, parent_id, legal_no, code, zone, valid_from)
                    VALUES (:t, :id, :parent, :legal, :code, 'Asia/Shanghai', :vf)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(org_id),
                    "parent": str(parent),
                    "legal": legal_no,
                    "code": code,
                    "vf": valid_from,
                },
            )

        for account in demo.DEMO_ACCOUNTS:
            conn.execute(
                text(
                    """
                    INSERT INTO gov.person (tenant_id, id, identity_key, state, valid_from)
                    VALUES (:t, :id, :key, :state, :vf)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(account.person_id),
                    "key": account.identity_key,
                    "state": account.state,
                    "vf": valid_from,
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO gov.role_grant
                      (tenant_id, id, person_id, org_id, role_code, actions, fields, valid_from)
                    VALUES (:t, :id, :person, :org, :role, CAST(:actions AS jsonb), CAST(:fields AS jsonb), :vf)
                    ON CONFLICT (tenant_id, id) DO UPDATE
                    SET actions = EXCLUDED.actions, fields = EXCLUDED.fields,
                        role_code = EXCLUDED.role_code, org_id = EXCLUDED.org_id
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(_grant_id(account)),
                    "person": str(account.person_id),
                    "org": str(account.org_id),
                    "role": account.role_code,
                    "actions": json.dumps(list(account.actions)),
                    "fields": json.dumps(list(account.fields)),
                    "vf": valid_from,
                },
            )

        for person_key, org_id, role_code, actions, fields in demo.EXTRA_GRANTS:
            person_id = demo.ACCOUNTS_BY_KEY[person_key].person_id
            conn.execute(
                text(
                    """
                    INSERT INTO gov.role_grant
                      (tenant_id, id, person_id, org_id, role_code, actions, fields, valid_from)
                    VALUES (:t, :id, :person, :org, :role, CAST(:actions AS jsonb), CAST(:fields AS jsonb), :vf)
                    ON CONFLICT (tenant_id, id) DO UPDATE
                    SET actions = EXCLUDED.actions, fields = EXCLUDED.fields,
                        role_code = EXCLUDED.role_code, org_id = EXCLUDED.org_id
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(uuid5(NAMESPACE_URL, f"nexus-grant:{person_key}:{org_id}")),
                    "person": str(person_id),
                    "org": str(org_id),
                    "role": role_code,
                    "actions": json.dumps(list(actions)),
                    "fields": json.dumps(list(fields)),
                    "vf": valid_from,
                },
            )

        conn.execute(
            text(
                """
                INSERT INTO plan.material (tenant_id, id, code, uom, family, valid_from)
                VALUES (:t, :id, 'MCU-3201', 'EA', 'chip', :vf)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {"t": str(demo.TENANT_ID), "id": str(demo.MATERIAL_ID), "vf": valid_from},
        )
        conn.execute(
            text(
                """
                INSERT INTO buy.supplier (tenant_id, id, org_id, legal_no, name, state, valid_from)
                VALUES (:t, :id, :org, '91310000SUP0001', '模拟电子元件供应商', 'active', :vf)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.SUPPLIER_ID),
                "org": str(demo.ORG_HUADONG),
                "vf": valid_from,
            },
        )
        for site_id, code, org_id in (
            (demo.SITE_SUZHOU, "WH-SUZHOU", demo.ORG_HUADONG),
            (demo.SITE_SHANGHAI, "WH-SHANGHAI", demo.ORG_SHANGHAI),
        ):
            conn.execute(
                text(
                    """
                    INSERT INTO logi.site (tenant_id, id, org_id, code, kind, zone, calendar)
                    VALUES (:t, :id, :org, :code, 'WH', 'Asia/Shanghai', 'D')
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(site_id),
                    "org": str(org_id),
                    "code": code,
                },
            )
        conn.execute(
            text(
                """
                INSERT INTO gov.connector
                  (tenant_id, id, org_id, source_key, scope_key, secret_ref, schedule, cursor_seq)
                VALUES (:t, :id, :org, 'DIRECTORY', 'demo-directory', 'vault://demo/directory', 'daily', 0)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_CONNECTOR_ID),
                "org": str(demo.ORG_HUADONG),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO risk.risk
                  (tenant_id, id, org_id, owner_id, fingerprint, level, detected_at, state)
                VALUES (:t, :id, :org, :owner, 'demo-risk-fingerprint', 2, :detected, 'open')
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_RISK_ID),
                "org": str(demo.ORG_HUADONG),
                "owner": str(demo.ACCOUNTS_BY_KEY["buyer"].person_id),
                "detected": valid_from + timedelta(days=1),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO risk.task
                  (tenant_id, id, risk_id, owner_id, due_at, state)
                VALUES (:t, :id, :risk, :owner, :due, 'open')
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_TASK_ID),
                "risk": str(demo.DEMO_RISK_ID),
                "owner": str(demo.ACCOUNTS_BY_KEY["buyer"].person_id),
                "due": now + timedelta(days=2),
            },
        )
        for notice_id, channel, stage, receipt in (
            (
                demo.DEMO_NOTICE_INAPP_ID,
                "in_app",
                "task_escalated",
                None,
            ),
            (
                demo.DEMO_NOTICE_FAILED_ID,
                "enterprise",
                "risk_escalated",
                json.dumps({"status": "timeout", "count": 1}),
            ),
        ):
            conn.execute(
                text(
                    """
                    INSERT INTO risk.notice
                      (tenant_id, id, task_id, recipient_id, channel, stage, dedup, receipt)
                    VALUES (:t, :id, :task, :recipient, :channel, :stage, :dedup, :receipt)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(notice_id),
                    "task": str(demo.DEMO_TASK_ID),
                    "recipient": str(demo.ACCOUNTS_BY_KEY["admin"].person_id),
                    "channel": channel,
                    "stage": stage,
                    "dedup": f"demo:{notice_id}",
                    "receipt": receipt,
                },
            )
        conn.execute(
            text(
                """
                INSERT INTO logi.stock
                  (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
                VALUES (:t, :id, :site, :mat, '01', 'B120', 900, 50, 100, 1)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_STOCK_SUZHOU_ID),
                "site": str(demo.SITE_SUZHOU),
                "mat": str(demo.MATERIAL_ID),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO logi.stock
                  (tenant_id, id, site_id, material_id, bin_code, lot, good, blocked, reserved, rev)
                VALUES (:t, :id, :site, :mat, '01', 'B120', 400, 0, 50, 1)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_STOCK_SHANGHAI_ID),
                "site": str(demo.SITE_SHANGHAI),
                "mat": str(demo.MATERIAL_ID),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO logi.move
                  (tenant_id, id, origin_id, target_id, material_id, ref_no, qty, shipped,
                   lost, returned, cancelled, received)
                VALUES (:t, :id, :origin, :target, :mat, 'M-700', 700, 700, 30, 0, 0, 400)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_MOVE_ID),
                "origin": str(demo.SITE_SUZHOU),
                "target": str(demo.SITE_SHANGHAI),
                "mat": str(demo.MATERIAL_ID),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO logi.journal
                  (tenant_id, id, stock_id, external, delta, before_state, after_state, occurred_at)
                VALUES (:t, :id, :stock, 'demo-journal-1', 900,
                        :before_state, :after_state, :at)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_JOURNAL_ID),
                "stock": str(demo.DEMO_STOCK_SUZHOU_ID),
                "before_state": '{"good":0,"blocked":0,"reserved":0}',
                "after_state": '{"good":900,"blocked":50,"reserved":100}',
                "at": valid_from + timedelta(days=1),
            },
        )
        for supplier_id, legal_no, name in (
            (demo.DEMO_TIER2_SUPPLIER_ID, "91310000SUP0002", "二级芯片供应商"),
            (demo.DEMO_TIER1B_SUPPLIER_ID, "91310000SUP0003", "一级供应商乙"),
            (demo.DEMO_TIER3_SUPPLIER_ID, "91310000SUP0004", "三级材料供应商"),
        ):
            conn.execute(
                text(
                    """
                    INSERT INTO buy.supplier
                      (tenant_id, id, org_id, legal_no, name, state, valid_from)
                    VALUES (:t, :id, :org, :legal, :name, 'active', :vf)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(supplier_id),
                    "org": str(demo.ORG_HUADONG),
                    "legal": legal_no,
                    "name": name,
                    "vf": valid_from,
                },
            )
        for edge_id, upstream, downstream, evidence in (
            ("00000000-0000-0000-0000-0000000000a1", demo.DEMO_TIER2_SUPPLIER_ID, demo.SUPPLIER_ID, "demo-survey-tier1"),
            ("00000000-0000-0000-0000-0000000000a2", demo.DEMO_TIER2_SUPPLIER_ID, demo.DEMO_TIER1B_SUPPLIER_ID, "demo-survey-tier1b"),
            ("00000000-0000-0000-0000-0000000000a3", demo.DEMO_TIER3_SUPPLIER_ID, demo.DEMO_TIER2_SUPPLIER_ID, "demo-survey-tier2"),
        ):
            conn.execute(
                text(
                    """
                    INSERT INTO buy.edge
                      (tenant_id, id, upstream_id, downstream_id, evidence, valid_from)
                    VALUES (:t, :id, :up, :down, :ev, :vf)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": edge_id,
                    "up": str(upstream),
                    "down": str(downstream),
                    "ev": evidence,
                    "vf": valid_from,
                },
            )
        conn.execute(
            text(
                """
                INSERT INTO buy.source
                  (tenant_id, id, supplier_id, material_id, site_id, ratio, valid_from)
                VALUES (:t, :id, :supplier, :material, :site, 1, :vf)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_SOURCE_TIER2_ID),
                "supplier": str(demo.DEMO_TIER2_SUPPLIER_ID),
                "material": str(demo.MATERIAL_ID),
                "site": str(demo.SITE_SUZHOU),
                "vf": valid_from,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO buy.cert
                  (tenant_id, source_id, customer, lots, cap, expires, evidence)
                VALUES (:t, :source, '模拟客户', 'B120', 1, :expires, 'demo-cert-tier2')
                ON CONFLICT (tenant_id, source_id, evidence) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "source": str(demo.DEMO_SOURCE_TIER2_ID),
                "expires": (datetime.now(UTC) + timedelta(days=180)).date(),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO logi.journal
                  (tenant_id, id, stock_id, external, delta, before_state, after_state, occurred_at)
                VALUES (:t, :id, :stock, 'demo-journal-out', -6000, :before_state, :after_state, :at)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_JOURNAL2_ID),
                "stock": str(demo.DEMO_STOCK_SUZHOU_ID),
                "before_state": '{"good":6900,"blocked":50,"reserved":100}',
                "after_state": '{"good":900,"blocked":50,"reserved":100}',
                "at": now - timedelta(days=1),
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO logi.shipment (tenant_id, id, ref_no, mode, carrier)
                VALUES (:t, :id, 'M-700', 'ROAD', '模拟承运商')
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {"t": str(demo.TENANT_ID), "id": str(demo.DEMO_SHIPMENT_ID)},
        )
        for index, cargo_id in enumerate(demo.DEMO_CARGO_IDS):
            conn.execute(
                text(
                    """
                    INSERT INTO logi.cargo
                      (tenant_id, id, shipment_id, move_id, box, seq, qty, uom)
                    VALUES (:t, :id, :shipment, :move, 'BOX-001', :seq, 200, 'EA')
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(cargo_id),
                    "shipment": str(demo.DEMO_SHIPMENT_ID),
                    "move": str(demo.DEMO_MOVE_ID),
                    "seq": index + 1,
                },
            )
        conn.execute(
            text(
                """
                INSERT INTO logi.leg
                  (tenant_id, id, shipment_id, origin_id, target_id, seq, planned_at, eta, actual_at)
                VALUES (:t, :id, :shipment, :origin, :target, 1, :planned, :eta, :actual)
                ON CONFLICT (tenant_id, id) DO NOTHING
                """
            ),
            {
                "t": str(demo.TENANT_ID),
                "id": str(demo.DEMO_LEG_ID),
                "shipment": str(demo.DEMO_SHIPMENT_ID),
                "origin": str(demo.SITE_SUZHOU),
                "target": str(demo.SITE_SHANGHAI),
                "planned": valid_from + timedelta(days=2),
                "eta": valid_from + timedelta(days=3),
                "actual": valid_from + timedelta(days=3, hours=2),
            },
        )
        # P08 指标分析演示：2026-07 至 2026-12 的销售订单/行/签收数据（全部为模拟数据）
        zone = ZoneInfo("Asia/Shanghai")
        indicator_orders = [
            ("SO-DEMO-2026-07-01", "客户甲", "2026-07-05 10:00", 100, [("100", "2026-07-04 09:00")]),
            ("SO-DEMO-2026-07-02", "客户乙", "2026-07-20 10:00", 50, [("50", "2026-07-19 16:00")]),
            ("SO-DEMO-2026-08-01", "客户甲", "2026-08-08 10:00", 80, [("80", "2026-08-07 15:00")]),
            ("SO-DEMO-2026-08-02", "客户丙", "2026-08-18 10:00", 50, []),
            ("SO-DEMO-2026-09-01", "客户乙", "2026-09-06 10:00", 60, [("60", "2026-09-05 14:00")]),
            (
                "SO-DEMO-2026-09-02",
                "客户丁",
                "2026-09-15 10:00",
                40,
                [("40", "2026-09-16 09:00")],
            ),
            ("SO-DEMO-2026-10-01", "客户甲", "2026-10-08 10:00", 70, [("70", "2026-10-07 16:00")]),
            (
                "SO-DEMO-2026-10-02",
                "客户丙",
                "2026-10-14 10:00",
                60,
                [("30", "2026-10-13 10:00"), ("30", "2026-10-14 09:00")],
            ),
            (
                "SO-DEMO-2026-10-03",
                "客户丁",
                "2026-10-22 10:00",
                25,
                [("25", "2026-10-22 11:00")],
            ),
            ("SO-DEMO-2026-11-01", "客户甲", "2026-11-05 10:00", 50, [("50", "2026-11-04 15:00")]),
            (
                "SO-DEMO-2026-11-02",
                "客户乙",
                "2026-11-12 10:00",
                50,
                [("30", "2026-11-11 10:00"), ("20", "2026-11-12 09:00")],
            ),
            ("SO-DEMO-2026-11-03", "客户丙", "2026-11-18 10:00", 30, [("15", "2026-11-17 10:00")]),
            ("SO-DEMO-2026-11-04", "客户丁", "2026-11-24 10:00", 20, []),
            ("SO-DEMO-2026-12-01", "客户甲", "2026-12-05 10:00", 60, [("60", "2026-12-04 16:00")]),
            ("SO-DEMO-2026-12-02", "客户乙", "2026-12-10 10:00", 45, [("45", "2026-12-09 11:00")]),
            ("SO-DEMO-2026-12-03", "客户丙", "2026-12-15 10:00", 30, [("20", "2026-12-14 12:00")]),
        ]
        for order_no, customer, due_text, line_qty, pods_spec in indicator_orders:
            sales_id = uuid5(NAMESPACE_URL, f"nexus-sales:{order_no}")
            line_id = uuid5(NAMESPACE_URL, f"nexus-sales-line:{order_no}:1")
            due_at = datetime.strptime(due_text, "%Y-%m-%d %H:%M").replace(tzinfo=zone)
            signed_total = sum(int(pod[0]) for pod in pods_spec)
            conn.execute(
                text(
                    """
                    INSERT INTO plan.sales
                      (tenant_id, id, org_id, customer, period, order_no)
                    VALUES (:t, :id, :org, :customer, :period, :order_no)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(sales_id),
                    "org": str(demo.ORG_HUADONG),
                    "customer": customer,
                    "period": due_text[:7] + "-01",
                    "order_no": order_no,
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO plan.line
                      (tenant_id, id, sales_id, material_id, seq, due_at, qty, open_qty)
                    VALUES (:t, :id, :sales, :mat, 1, :due_at, :qty, :open_qty)
                    ON CONFLICT (tenant_id, id) DO NOTHING
                    """
                ),
                {
                    "t": str(demo.TENANT_ID),
                    "id": str(line_id),
                    "sales": str(sales_id),
                    "mat": str(demo.MATERIAL_ID),
                    "due_at": due_at,
                    "qty": str(line_qty),
                    "open_qty": max(0, line_qty - signed_total),
                },
            )
            for pod_index, (pod_qty, signed_text) in enumerate(pods_spec, start=1):
                signed_at = datetime.strptime(signed_text, "%Y-%m-%d %H:%M").replace(tzinfo=zone)
                pod_id = uuid5(NAMESPACE_URL, f"nexus-sales-pod:{order_no}:{pod_index}")
                conn.execute(
                    text(
                        """
                        INSERT INTO plan.pod (tenant_id, id, line_id, external, qty, signed_at)
                        VALUES (:t, :id, :line, :ext, :qty, :signed_at)
                        ON CONFLICT (tenant_id, id) DO NOTHING
                        """
                    ),
                    {
                        "t": str(demo.TENANT_ID),
                        "id": str(pod_id),
                        "line": str(line_id),
                        "ext": f"POD-DEMO-{order_no}-{pod_index}",
                        "qty": pod_qty,
                        "signed_at": signed_at,
                    },
                )
        conn.commit()


def _grant_id(account: demo.DemoAccount):
    return uuid5(NAMESPACE_URL, f"nexus-grant:{account.identity_key}")


def main() -> int:
    from app.core.config import get_settings

    settings = get_settings()
    database_url = os.environ.get("NEXUS_DATABASE_URL", settings.database_url)
    name = _assert_safe_database(database_url)
    engine = create_db_engine(database_url)
    try:
        seed_data(engine)
    finally:
        engine.dispose()
    print(f"演示数据已写入 {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
