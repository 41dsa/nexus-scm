"""本地演示用的模拟身份与授权数据。

只在本地开发与自动化测试中使用，不接触真实企业目录。
生产环境的账号由企业身份提供方与权限岗建立。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

# 固定 UUID，保证本地演示与自动化测试可复现。
TENANT_ID = UUID("00000000-0000-0000-0000-000000000001")
OTHER_TENANT_ID = UUID("00000000-0000-0000-0000-000000000002")

ORG_ROOT = UUID("00000000-0000-0000-0000-000000000010")
ORG_HUADONG = UUID("00000000-0000-0000-0000-000000000011")
ORG_HUABEI = UUID("00000000-0000-0000-0000-000000000012")
ORG_SHANGHAI = UUID("00000000-0000-0000-0000-000000000013")

PERSON_DIRECTOR = UUID("00000000-0000-0000-0000-000000000020")
PERSON_BUYER = UUID("00000000-0000-0000-0000-000000000021")
PERSON_PLANNER = UUID("00000000-0000-0000-0000-000000000022")
PERSON_FINANCE = UUID("00000000-0000-0000-0000-000000000023")
PERSON_ADMIN = UUID("00000000-0000-0000-0000-000000000024")

SUPPLIER_ID = UUID("00000000-0000-0000-0000-000000000030")
MATERIAL_ID = UUID("00000000-0000-0000-0000-000000000031")
SITE_SUZHOU = UUID("00000000-0000-0000-0000-000000000040")
SITE_SHANGHAI = UUID("00000000-0000-0000-0000-000000000041")

DEMO_CONNECTOR_ID = UUID("00000000-0000-0000-0000-000000000050")
DEMO_RISK_ID = UUID("00000000-0000-0000-0000-000000000060")
DEMO_TASK_ID = UUID("00000000-0000-0000-0000-000000000061")
DEMO_NOTICE_INAPP_ID = UUID("00000000-0000-0000-0000-000000000070")
DEMO_NOTICE_FAILED_ID = UUID("00000000-0000-0000-0000-000000000071")
DEMO_STOCK_SUZHOU_ID = UUID("00000000-0000-0000-0000-000000000080")
DEMO_STOCK_SHANGHAI_ID = UUID("00000000-0000-0000-0000-000000000081")
DEMO_MOVE_ID = UUID("00000000-0000-0000-0000-000000000082")
DEMO_JOURNAL_ID = UUID("00000000-0000-0000-0000-000000000083")
DEMO_JOURNAL2_ID = UUID("00000000-0000-0000-0000-000000000084")
DEMO_SHIPMENT_ID = UUID("00000000-0000-0000-0000-0000000000b3")
DEMO_CARGO_IDS = (
    UUID("00000000-0000-0000-0000-0000000000b0"),
    UUID("00000000-0000-0000-0000-0000000000b1"),
    UUID("00000000-0000-0000-0000-0000000000b2"),
)
DEMO_LEG_ID = UUID("00000000-0000-0000-0000-0000000000b4")
DEMO_TIER2_SUPPLIER_ID = UUID("00000000-0000-0000-0000-000000000090")
DEMO_TIER1B_SUPPLIER_ID = UUID("00000000-0000-0000-0000-000000000091")
DEMO_TIER3_SUPPLIER_ID = UUID("00000000-0000-0000-0000-000000000092")
DEMO_SOURCE_TIER2_ID = UUID("00000000-0000-0000-0000-000000000093")


@dataclass(frozen=True)
class DemoAccount:
    """一个演示账号。"""

    key: str
    display_name: str
    person_id: UUID
    identity_key: str
    org_ids: tuple[UUID, ...]
    role_code: str
    actions: tuple[str, ...]
    fields: tuple[str, ...]
    state: str = "active"

    @property
    def org_id(self) -> UUID:
        return self.org_ids[0]


# 岗位与权限模型与 docs/Nexus-SCM.html 的角色一致：
# 供应链总监、采购经理、计划员、财务经理、系统管理员。
DEMO_ACCOUNTS: tuple[DemoAccount, ...] = (
    DemoAccount(
        key="director",
        display_name="供应链总监",
        person_id=PERSON_DIRECTOR,
        identity_key="demo-director",
        org_ids=(ORG_HUADONG, ORG_HUABEI),
        role_code="supply_chain_director",
        actions=("*.*",),
        fields=("*",),
    ),
    DemoAccount(
        key="buyer",
        display_name="采购经理",
        person_id=PERSON_BUYER,
        identity_key="demo-buyer",
        org_ids=(ORG_HUADONG,),
        role_code="purchase_manager",
        actions=(
            "assistant.read",
            "assistant.ask",
            "assistant.brief",
            "knowledge.read",
            "suppliers.read",
            "suppliers.register",
            "supplier-profiles.read",
            "supplier-profiles.remedy",
            "scores.read",
            "scores.calculate",
            "scores.weights",
            "supplier-performance.read",
            "tiers.read",
            "tiers.document",
            "shipments.read",
            "tracking.read",
            "journeys.read",
            "journeys.contact",
            "orders.read",
            "order-history.read",
            "transfers.read",
            "transfers.propose",
            "transfers.reserve",
            "transfers.dispatch",
            "transfers.release",
            "transfers.cancel",
            "transfers.loss",
            "purchase-lines.read",
            "purchase-lines.expedite",
            "purchase-lines.reply",
            "commitments.read",
            "commitments.revise",
            "shortages.read",
            "shortages.allocate",
            "shortages.transfer",
            "session.read",
            "tasks.read",
            "tasks.claim",
            "tasks.transfer",
            "tasks.complete",
            "risks.read",
            "risks.assign",
            "risks.export",
            "jobs.read",
            "notifications.read",
            "notifications.subscribe",
            "nodes.read",
            "dashboard.read",
            "workspace.read",
            "workspace.save-view",
        ),
        fields=("amount", "cost", "price", "quantity", "due_at", "*"),
    ),
    DemoAccount(
        key="planner",
        display_name="计划员",
        person_id=PERSON_PLANNER,
        identity_key="demo-planner",
        org_ids=(ORG_HUADONG,),
        role_code="planner",
        actions=(
            "assistant.read",
            "assistant.ask",
            "assistant.brief",
            "knowledge.read",
            "orders.read",
            "risks.read",
            "tracking.read",
            "journeys.read",
            "journeys.contact",
            "order-history.read",
            "forecasts.read",
            "jobs.read",
            "forecasts.predict",
            "forecasts.adjust",
            "forecasts.backtest",
            "replenishments.read",
            "replenishments.calculate",
            "replenishments.submit",
            "inventory.read",
            "inventory-health.read",
            "shortages.read",
            "shortages.allocate",
            "session.read",
            "tasks.read",
            "tasks.claim",
            "tasks.complete",
            "dashboard.read",
        ),
        fields=("quantity", "due_at", "shortage", "*"),
    ),
    DemoAccount(
        key="finance",
        display_name="财务经理",
        person_id=PERSON_FINANCE,
        identity_key="demo-finance",
        org_ids=(ORG_HUADONG,),
        role_code="finance_manager",
        actions=(
            "returns.read",
            "assistant.read",
            "assistant.ask",
            "assistant.brief",
            "knowledge.read",
            "benefits.read",
            "benefits.review",
            "savings.read",
            "savings.baseline",
            "savings.allocate",
            "savings.reverse",
            "risks.read",
            "risks.assign",
            "risks.export",
            "jobs.read",
            "approvals.read",
            "approvals.submit",
            "approvals.withdraw",
            "approvals.vote",
            "actions.read",
            "actions.status",
            "actions.attach",
            "session.read",
            "tasks.read",
            "tasks.claim",
            "dashboard.read",
        ),
        fields=("amount", "cost", "budget", "gross", "hours", "currency", "*"),
    ),
    DemoAccount(
        key="admin",
        display_name="系统管理员",
        person_id=PERSON_ADMIN,
        identity_key="demo-admin",
        org_ids=(ORG_HUADONG,),
        role_code="system_admin",
        actions=(
            "risk-trends.read",
            "intelligence.read",
            "intelligence.ingest",
            "intelligence.confirm",
            "intelligence.dismiss",
            "nodes.read",
            "dashboard.read",
            "dashboard.refresh",
            "quality.read",
            "quality.scan",
            "quality.fix",
            "quality.verify",
            "agent-config.read",
            "agent-config.save",
            "agent-config.publish",
            "agent-config.rollback",
            "delays.read",
            "delays.correct",
            "map.read",
            "map.import-nodes",
            "imports.preview",
            "imports.commit",
            "imports.read",
            "connectors.read",
            "connectors.test",
            "connectors.configure",
            "connectors.switch",
            "batches.open",
            "batches.close",
            "returns.read",
            "runs.read",
            "runs.replay",
            "runs.export",
            "assistant.read",
            "assistant.ask",
            "assistant.brief",
            "knowledge.read",
            "users.read",
            "users.sync",
            "users.transfer",
            "users.disable",
            "users.handover",
            "permissions.read",
            "permissions.grant",
            "permissions.preview",
            "permissions.revoke",
            "organizations.read",
            "organizations.create",
            "organizations.preview",
            "organizations.move",
            "organizations.close",
            "audits.read",
            "audits.export",
            "approval-routes.read",
            "approval-routes.configure",
            "approval-routes.preview",
            "approval-routes.delegate",
            "approval-routes.reroute",
            "jobs.read",
            "jobs.cancel",
            "files.create",
            "files.complete",
            "files.download",
            "session.read",
            "tasks.read",
            "notifications.read",
            "notifications.subscribe",
            "notifications.retry",
            "connectors.read",
            "connectors.test",
            "connectors.configure",
            "connectors.switch",
            "master-data.read",
            "master-data.propose",
            "master-data.review",
            "master-data.disable",
            "inventory.read",
            "inventory.correct",
            "indicators.read",
            "orders.read",
            "efficiency.read",
            "efficiency.compare",
            "savings.read",
            "savings.baseline",
            "savings.allocate",
            "savings.reverse",
            "agents.read",
            "agents.run",
            "agents.pause",
            "knowledge.read",
            "knowledge.create",
            "knowledge.review",
            "knowledge.revoke",
            "policies.read",
            "policies.draft",
            "policies.replay",
            "policies.publish",
            "policies.disable",
            "inventory-health.read",
            "suppliers.read",
            "suppliers.register",
            "suppliers.export",
            "tiers.read",
            "tiers.document",
            "workspace.read",
            "workspace.save-view",
            "shipments.read",
            "tracking.read",
            "journeys.read",
            "journeys.contact",
            "forecasts.read",
            "forecasts.predict",
            "forecasts.adjust",
            "forecasts.backtest",
            "orders.read",
            "order-history.read",
            "risks.read",
            "risks.assign",
            "risks.export",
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
                    "purchase-lines.read",
            "purchase-lines.expedite",
            "purchase-lines.reply",
            "transfers.read",
            "transfers.propose",
            "transfers.reserve",
            "transfers.dispatch",
            "transfers.release",
            "transfers.cancel",
            "transfers.loss",
),
        fields=("*",),
    ),
)

ACCOUNTS_BY_KEY = {account.key: account for account in DEMO_ACCOUNTS}

# 演示账号在其他组织的受限岗位，用于验证切换组织后权限与缓存变化。
EXTRA_GRANTS: tuple[tuple[str, UUID, str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "director",
        ORG_HUABEI,
        "branch_viewer",
        ("dashboard.read", "workspace.read", "tasks.read", "tasks.claim", "risks.read"),
        ("quantity", "due_at"),
    ),
    (
        "buyer",
        ORG_SHANGHAI,
        "purchase_viewer",
        ("orders.read", "suppliers.read", "session.read"),
        ("quantity",),
    ),
)


def grant_window() -> tuple[datetime, datetime | None]:
    """演示授权的有效期：从现在往前一天开始，长期有效。"""
    now = datetime.now(UTC)
    return now - timedelta(days=1), None
