"""授权求值。

有效范围 = 当前身份与岗位许可 ∩ 租户和组织边界 ∩ 对象、动作及字段许可。
任何明确拒绝优先。

授权数据来自 gov.role_grant 与 gov.delegation，逐请求现查，
不依赖长时有效的登录声明，因此撤权在下一次请求即生效。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.errors import DomainError

# 动作代码格式：<资源>.<动作>，资源段可用 * 通配。
# 显式拒绝以 ! 前缀表示，任何明确拒绝都优先于允许。
DENY_PREFIX = "!"

# 通配字段，表示该维度不受限。
FIELD_ANY = "*"

# 默认不敏感字段之外的敏感字段集合，供脱敏使用。
SENSITIVE_FIELDS = frozenset(
    {
        "amount",
        "cost",
        "budget",
        "price",
        "value",
        "gross",
        "hours",
    }
)


@dataclass(frozen=True)
class Grant:
    """一条岗位授权。"""

    grant_id: UUID
    person_id: UUID
    org_id: UUID
    role_code: str
    actions: tuple[str, ...]
    fields: tuple[str, ...]
    valid_from: datetime
    valid_to: datetime | None
    delegated_from: UUID | None = None

    def active_at(self, moment: datetime) -> bool:
        if moment < self.valid_from:
            return False
        return self.valid_to is None or moment < self.valid_to


@dataclass
class Scope:
    """某个组织下的有效授权集合。"""

    org_id: UUID
    role_codes: set[str] = field(default_factory=set)
    allowed_actions: set[str] = field(default_factory=set)
    denied_actions: set[str] = field(default_factory=set)
    allowed_fields: set[str] = field(default_factory=set)
    denied_fields: set[str] = field(default_factory=set)
    grants: list[Grant] = field(default_factory=list)

    @property
    def has_any_grant(self) -> bool:
        return bool(self.grants)

    def allows(self, action: str) -> bool:
        """动作是否被允许。明确拒绝优先。"""
        if action in self.denied_actions or "*.*" in self.denied_actions:
            return False
        if action in self.allowed_actions or "*.*" in self.allowed_actions:
            return True
        resource, _, verb = action.partition(".")
        if resource and verb:
            for denied in self.denied_actions:
                d_resource, _, d_verb = denied.partition(".")
                if (d_resource in (resource, "*")) and (d_verb in (verb, "*")):
                    return False
            if f"{resource}.*" in self.allowed_actions:
                return True
            if f"*.{verb}" in self.allowed_actions:
                return True
        return False

    def allows_field(self, field_name: str) -> bool:
        """字段是否可见。金额等敏感字段须在授权字段集合内。"""
        if field_name in self.denied_fields:
            return False
        if field_name in self.allowed_fields:
            return True
        return FIELD_ANY in self.allowed_fields

    def action_codes(self) -> list[str]:
        return sorted(self.allowed_actions - self.denied_actions)


def _as_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return (value,)
        value = parsed
    if isinstance(value, dict):
        return tuple(str(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return (str(value),)


def _split_denied(values: tuple[str, ...]) -> tuple[set[str], set[str]]:
    allowed: set[str] = set()
    denied: set[str] = set()
    for item in values:
        if item.startswith(DENY_PREFIX):
            denied.add(item[len(DENY_PREFIX) :])
        else:
            allowed.add(item)
    return allowed, denied


def load_scope(
    session: Session,
    *,
    tenant_id: UUID,
    person_id: UUID,
    org_id: UUID,
    moment: datetime | None = None,
) -> Scope:
    """读取某人在某组织下的有效授权。

    只读当前租户的行策略范围内数据；组织必须在令牌授权范围内另行校验。
    """
    at = moment or datetime.now(UTC)
    rows = session.execute(
        text(
            """
            SELECT g.id, g.person_id, g.org_id, g.role_code, g.actions, g.fields,
                   g.valid_from, g.valid_to,
                   CASE WHEN g.person_id = :person THEN NULL ELSE g.person_id END AS delegated_from
            FROM gov.role_grant g
            WHERE g.tenant_id = :tenant
              AND g.org_id = :org
              AND g.valid_from <= :at
              AND (g.valid_to IS NULL OR g.valid_to > :at)
              AND (
                    g.person_id = :person
                 OR EXISTS (
                      SELECT 1 FROM gov.delegation d
                      WHERE d.tenant_id = g.tenant_id
                        AND d.grant_id = g.id
                        AND d.delegate_id = :person
                        AND d.valid_from <= :at
                        AND (d.valid_to IS NULL OR d.valid_to > :at)
                 )
              )
            """
        ),
        {
            "tenant": str(tenant_id),
            "org": str(org_id),
            "person": str(person_id),
            "at": at,
        },
    ).all()

    grants: list[Grant] = []
    for row in rows:
        grants.append(
            Grant(
                grant_id=row[0],
                person_id=row[1],
                org_id=row[2],
                role_code=row[3],
                actions=_as_tuple(row[4]),
                fields=_as_tuple(row[5]),
                valid_from=row[6],
                valid_to=row[7],
                delegated_from=row[8],
            )
        )
    return combine_grants(org_id, grants)


def combine_grants(org_id: UUID, grants: list[Grant]) -> Scope:
    """按授权交集规则合并多个岗位授权。

    动作取并集；字段取交集（同一字段必须在所有受限岗位中都被授权）；
    带 ! 前缀的显式拒绝优先。
    """
    scope = Scope(org_id=org_id)
    scope.grants = list(grants)
    for grant in grants:
        scope.role_codes.add(grant.role_code)
    action_allowed: set[str] = set()
    action_denied: set[str] = set()
    field_allowed: set[str] | None = None
    field_denied: set[str] = set()
    restricted_field_grants = 0

    for grant in scope.grants:
        granted, refused = _split_denied(grant.actions)
        action_allowed |= granted
        action_denied |= refused
        granted_fields, refused_fields = _split_denied(grant.fields)
        field_denied |= refused_fields
        # "*" 或只有 "!字段" 拒绝项的岗位不构成字段白名单约束。
        if FIELD_ANY in granted_fields or not granted_fields:
            continue
        restricted_field_grants += 1
        if field_allowed is None:
            field_allowed = set(granted_fields)
        else:
            field_allowed &= granted_fields

    scope.allowed_actions = action_allowed
    scope.denied_actions = action_denied
    if scope.grants and restricted_field_grants == 0:
        scope.allowed_fields = {FIELD_ANY}
    elif field_allowed is not None:
        scope.allowed_fields = field_allowed
    else:
        scope.allowed_fields = set()
    scope.denied_fields = field_denied
    return scope


def require_action(scope: Scope, action: str) -> None:
    """动作无权时抛 403。"""
    if not scope.allows(action):
        raise DomainError(403, "DENIED", f"无权执行动作 {action}")


def require_field(scope: Scope, field_name: str) -> None:
    """字段无权时抛 403，并说明是哪个字段。"""
    if not scope.allows_field(field_name):
        raise DomainError(403, "DENIED", f"无权查看字段 {field_name}", field=field_name)


def redact(
    payload: dict[str, Any],
    scope: Scope,
    *,
    sensitive_only: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """按字段授权脱敏。

    返回脱敏后的字典与被遮蔽的字段名列表。
    无权字段一律置为 None 并从合计、排序与提示中排除。
    """
    redacted = dict(payload)
    hidden: list[str] = []
    for key in list(payload):
        is_sensitive = key in SENSITIVE_FIELDS
        if sensitive_only and not is_sensitive:
            continue
        if not scope.allows_field(key):
            redacted[key] = None
            hidden.append(key)
    return redacted, hidden


def drop_hidden_totals(
    payload: dict[str, Any],
    hidden: list[str],
) -> dict[str, Any]:
    """去掉依赖被遮蔽字段的合计与计数。"""
    result = dict(payload)
    for key in ("total", "total_amount", "amount_total", "sum", "count_amount"):
        if key in result and any(
            field_name in key for field_name in hidden
        ):
            result[key] = None
    return result
