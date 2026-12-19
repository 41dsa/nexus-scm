"""GET /session 当前身份范围。

从企业登录返回的初始组织开始，切换组织后重新获取。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.core.authorization import Scope
from app.core.deps import RequestContext, current_scope, request_context

router = APIRouter(tags=["基础服务"])


@router.get("/session")
def get_session(
    context: Annotated[RequestContext, Depends(request_context)],
    scope: Annotated[Scope, Depends(current_scope)],
) -> dict[str, object]:
    """返回当前自然人、可见组织与有效动作权限。

    权限是当前组织的岗位授权交集，撤权后下一次请求即反映变化。
    """
    return {
        "person_id": str(context.principal.person_id),
        "org_ids": [str(org) for org in context.principal.org_ids],
        "permissions": scope.action_codes(),
        "trace": context.trace,
    }
