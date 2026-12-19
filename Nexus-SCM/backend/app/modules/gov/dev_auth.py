"""本地开发登录入口。

仅在 NEXUS_OIDC_DEV_MODE=true 时挂载，生产环境必须关闭。
它等价于本地模拟身份提供方，用来给演示账号签发短期令牌。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from app.core.errors import DomainError
from app.core.identity import MockIdentityProvider
from app.modules.gov import seed as demo

router = APIRouter(tags=["本地开发"], include_in_schema=False)


class DevSessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str


@router.post("/dev/session")
def dev_session(payload: DevSessionInput) -> dict[str, Any]:
    account = demo.ACCOUNTS_BY_KEY.get(payload.account)
    if account is None:
        raise DomainError(400, "BAD_INPUT", "未知的演示账号", field="account")
    token = MockIdentityProvider().issue(
        tenant_id=demo.TENANT_ID,
        person_id=account.person_id,
        identity_key=account.identity_key,
        org_ids=list(account.org_ids),
    )
    return {
        "token": token,
        "person_id": str(account.person_id),
        "org_id": str(account.org_id),
        "org_ids": [str(o) for o in account.org_ids],
        "display_name": account.display_name,
        "account": account.key,
    }
