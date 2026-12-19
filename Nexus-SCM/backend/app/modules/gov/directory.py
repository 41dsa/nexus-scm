"""企业身份目录连接器。

真实环境从企业身份目录（OIDC / HR / IAM）同步成员；
当前没有真实目录接入条件，提供可替换的模拟目录服务。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True)
class DirectoryMember:
    """目录中的一名成员。"""

    identity_key: str
    org_id: UUID
    state: str
    valid_from: datetime
    valid_to: datetime | None
    role_code: str
    actions: tuple[str, ...]
    fields: tuple[str, ...]


class DirectoryProvider(Protocol):
    """身份目录适配器接口。"""

    def fetch(self, connector: dict[str, Any]) -> list[DirectoryMember]: ...


class MockDirectoryProvider:
    """本地模拟目录：按连接器范围键生成稳定的成员条目。

    同一连接器重复同步不会产生重复账号；真实对接时替换为
    DirectoryProvider 实现即可，业务同步逻辑不变。
    """

    def fetch(self, connector: dict[str, Any]) -> list[DirectoryMember]:
        org_id = connector["org_id"]
        scope = str(connector["scope_key"])
        now = datetime.now(UTC)
        return [
            DirectoryMember(
                identity_key=f"{scope}-001",
                org_id=org_id,
                state="active",
                valid_from=now - timedelta(minutes=1),
                valid_to=None,
                role_code="directory_member",
                actions=("session.read", "workspace.read", "tasks.read"),
                fields=("quantity", "due_at"),
            ),
            DirectoryMember(
                identity_key=f"{scope}-002",
                org_id=org_id,
                state="active",
                valid_from=now - timedelta(minutes=1),
                valid_to=None,
                role_code="directory_member",
                actions=("session.read", "workspace.read", "tasks.read"),
                fields=("quantity", "due_at"),
            ),
        ]


def get_directory_provider() -> DirectoryProvider:
    return MockDirectoryProvider()
