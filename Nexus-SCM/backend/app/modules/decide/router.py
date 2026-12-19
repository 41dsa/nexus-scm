"""智能决策模块路由。"""

from __future__ import annotations

from fastapi import APIRouter

from app.modules.decide.actions import router as actions_router
from app.modules.decide.approvals import router as approvals_router
from app.modules.decide.events import router as events_router

router = APIRouter()
router.include_router(approvals_router)
router.include_router(actions_router)
router.include_router(events_router)
