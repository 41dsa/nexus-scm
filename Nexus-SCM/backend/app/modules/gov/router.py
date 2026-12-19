"""治理模块路由。"""

from __future__ import annotations

from fastapi import APIRouter

from app.modules.gov.jobs import router as jobs_router
from app.modules.gov.session import router as session_router
from app.modules.gov.users import router as users_router

router = APIRouter()
router.include_router(session_router)
router.include_router(jobs_router)
router.include_router(users_router)
