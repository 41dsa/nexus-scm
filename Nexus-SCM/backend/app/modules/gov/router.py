"""治理模块路由。"""

from __future__ import annotations

from fastapi import APIRouter

from app.modules.gov.session import router as session_router

router = APIRouter()
router.include_router(session_router)
