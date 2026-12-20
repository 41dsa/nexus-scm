"""治理模块路由。"""

from __future__ import annotations

from fastapi import APIRouter

from app.modules.gov.agent_config import router as agent_config_router
from app.modules.gov.agents import router as agents_router
from app.modules.gov.approval_routes import router as approval_routes_router
from app.modules.gov.assistant import router as assistant_router
from app.modules.gov.audits import router as audits_router
from app.modules.gov.batches import router as batches_router
from app.modules.gov.connectors import router as connectors_router
from app.modules.gov.dashboard import router as dashboard_router
from app.modules.gov.delays import router as delays_router
from app.modules.gov.efficiency import router as efficiency_router
from app.modules.gov.events import router as events_router
from app.modules.gov.files import router as files_router
from app.modules.gov.forecasts import router as forecasts_router
from app.modules.gov.imports import router as imports_router
from app.modules.gov.indicators import router as indicators_router
from app.modules.gov.intelligence import router as intelligence_router
from app.modules.gov.inventory import router as inventory_router
from app.modules.gov.inventory_health import router as inventory_health_router
from app.modules.gov.jobs import router as jobs_router
from app.modules.gov.journeys import router as journeys_router
from app.modules.gov.knowledge import router as knowledge_router
from app.modules.gov.map import router as map_router
from app.modules.gov.master_data import router as master_data_router
from app.modules.gov.nodes import router as nodes_router
from app.modules.gov.notifications import router as notifications_router
from app.modules.gov.order_history import router as order_history_router
from app.modules.gov.orders import router as orders_router
from app.modules.gov.orgs import router as orgs_router
from app.modules.gov.permissions import router as permissions_router
from app.modules.gov.policies import router as policies_router
from app.modules.gov.purchase_lines import router as purchase_lines_router
from app.modules.gov.quality import router as quality_router
from app.modules.gov.returns import router as returns_router
from app.modules.gov.risk_trends import router as risk_trends_router
from app.modules.gov.risks import router as risks_router
from app.modules.gov.runs import router as runs_router
from app.modules.gov.savings import router as savings_router
from app.modules.gov.session import router as session_router
from app.modules.gov.shipments import router as shipments_router
from app.modules.gov.suppliers import router as suppliers_router
from app.modules.gov.tasks import router as tasks_router
from app.modules.gov.tiers import router as tiers_router
from app.modules.gov.tracking import router as tracking_router
from app.modules.gov.transfers import router as transfers_router
from app.modules.gov.users import router as users_router
from app.modules.gov.workspace import router as workspace_router

router = APIRouter()
router.include_router(session_router)
router.include_router(runs_router)
router.include_router(risks_router)
router.include_router(risk_trends_router)
router.include_router(quality_router)
router.include_router(transfers_router)
router.include_router(purchase_lines_router)
router.include_router(intelligence_router)
router.include_router(approval_routes_router)
router.include_router(dashboard_router)
router.include_router(nodes_router)
router.include_router(delays_router)
router.include_router(returns_router)
router.include_router(savings_router)
router.include_router(jobs_router)
router.include_router(knowledge_router)
router.include_router(map_router)
router.include_router(users_router)
router.include_router(files_router)
router.include_router(batches_router)
router.include_router(efficiency_router)
router.include_router(events_router)
router.include_router(audits_router)
router.include_router(assistant_router)
router.include_router(agents_router)
router.include_router(agent_config_router)
router.include_router(permissions_router)
router.include_router(orgs_router)
router.include_router(orders_router)
router.include_router(tracking_router)
router.include_router(order_history_router)
router.include_router(journeys_router)
router.include_router(imports_router)
router.include_router(forecasts_router)
router.include_router(policies_router)
router.include_router(tasks_router)
router.include_router(notifications_router)
router.include_router(connectors_router)
router.include_router(workspace_router)
router.include_router(master_data_router)
router.include_router(indicators_router)
router.include_router(inventory_router)
router.include_router(inventory_health_router)
router.include_router(suppliers_router)
router.include_router(tiers_router)
router.include_router(shipments_router)
