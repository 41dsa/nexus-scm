"""企业身份适配。

登录由企业身份提供方完成。本模块只负责校验令牌并解析租户与人员，
不保存凭据，不向浏览器暴露服务密钥。

真实部署走 OIDC 的 JWKS 校验；本地开发用签发式模拟提供方，
两种提供方产出同一份 Principal，业务代码不感知差异。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

import jwt
from jwt import PyJWKClient

from app.core.config import get_settings
from app.core.errors import DomainError


@dataclass(frozen=True)
class Principal:
    """通过身份校验的自然人。

    tenant_id 只来自令牌，客户端无法指定。
    """

    tenant_id: UUID
    person_id: UUID
    identity_key: str
    org_ids: tuple[UUID, ...]
    claims: dict[str, Any]

    @property
    def trace(self) -> str:
        return str(self.claims.get("trace") or f"tr-{self.person_id.hex[:16]}")


class IdentityProvider(Protocol):
    """身份提供方接口。实现必须是无状态的。"""

    def verify(self, token: str) -> Principal: ...


def _unauthorized(message: str = "凭证失效") -> DomainError:
    return DomainError(401, "AUTH_REQUIRED", message)


class OidcProvider:
    """按企业 OIDC 服务的 JWKS 校验访问令牌。"""

    def __init__(self, issuer: str, audience: str, jwks_url: str, *, jwk_client: Any = None) -> None:
        self._issuer = issuer
        self._audience = audience
        self._jwk_client = jwk_client or PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=300)

    def verify(self, token: str) -> Principal:
        try:
            signing_key = self._jwk_client.get_signing_key_from_jwt(token)
            key = getattr(signing_key, "key", signing_key)
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256", "ES256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["exp", "iat", "sub"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise _unauthorized("令牌已过期") from exc
        except jwt.InvalidTokenError as exc:
            raise _unauthorized() from exc

        return principal_from_claims(claims)


class MockIdentityProvider:
    """本地模拟身份提供方。

    令牌由本地密钥签发，只用于开发与自动化测试。
    生产环境必须关闭（NEXUS_OIDC_DEV_MODE=false 且配置真实 issuer）。
    """

    ALGORITHM = "HS256"
    DEV_SECRET = "nexus-local-dev-only-not-for-production"
    LIFETIME_SECONDS = 3600

    def __init__(self, secret: str | None = None) -> None:
        self._secret = secret or self.DEV_SECRET

    def issue(
        self,
        *,
        tenant_id: UUID | str,
        person_id: UUID | str,
        identity_key: str,
        org_ids: list[UUID | str],
        expires_in: int | None = None,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {
            "tenant_id": str(tenant_id),
            "person_id": str(person_id),
            "identity_key": identity_key,
            "org_ids": [str(o) for o in org_ids],
            "iss": "nexus-local",
            "aud": "nexus-scm",
            "sub": identity_key,
            "iat": now,
            "exp": now + (expires_in if expires_in is not None else self.LIFETIME_SECONDS),
        }
        if extra_claims:
            payload.update(extra_claims)
        return jwt.encode(payload, self._secret, algorithm=self.ALGORITHM)

    def verify(self, token: str) -> Principal:
        try:
            claims = jwt.decode(
                token,
                self._secret,
                algorithms=[self.ALGORITHM],
                audience="nexus-scm",
                issuer="nexus-local",
                options={"require": ["exp", "iat", "sub", "tenant_id", "person_id"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise _unauthorized("令牌已过期") from exc
        except jwt.InvalidTokenError as exc:
            raise _unauthorized() from exc
        return principal_from_claims(claims)


def principal_from_claims(claims: dict[str, Any]) -> Principal:
    """把已校验的令牌声明转换为 Principal。"""
    tenant_id = _parse_uuid(claims.get("tenant_id"), "令牌缺少租户标识")
    person_id = _parse_uuid(claims.get("person_id"), "令牌缺少人员标识")
    org_ids = claims.get("org_ids") or []
    if not isinstance(org_ids, list):
        raise _unauthorized("令牌组织范围格式错误")
    return Principal(
        tenant_id=tenant_id,
        person_id=person_id,
        identity_key=str(claims.get("identity_key") or claims.get("sub") or ""),
        org_ids=tuple(_parse_uuid(o, "令牌组织范围格式错误") for o in org_ids),
        claims=dict(claims),
    )


def _parse_uuid(value: Any, message: str) -> UUID:
    if not value:
        raise _unauthorized(message)
    try:
        return UUID(str(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise _unauthorized(message) from exc


_provider: IdentityProvider | None = None


def get_identity_provider() -> IdentityProvider:
    """按配置选择身份提供方。"""
    global _provider
    if _provider is not None:
        return _provider

    settings = get_settings()
    if settings.oidc_dev_mode:
        _provider = MockIdentityProvider()
    else:
        if not (settings.oidc_issuer and settings.oidc_jwks_url):
            raise RuntimeError(
                "未配置企业身份提供方：需要 NEXUS_OIDC_ISSUER 与 NEXUS_OIDC_JWKS_URL，"
                "或在本地开发时设置 NEXUS_OIDC_DEV_MODE=true"
            )
        _provider = OidcProvider(
            issuer=settings.oidc_issuer,
            audience=settings.oidc_audience,
            jwks_url=settings.oidc_jwks_url,
        )
    return _provider


def reset_identity_provider() -> None:
    """清空缓存的提供方。配置变更与测试用。"""
    global _provider
    _provider = None


def bearer_token(authorization: str | None) -> str:
    """从 Authorization 头取出令牌。"""
    if not authorization:
        raise _unauthorized("缺少访问令牌")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("访问令牌格式错误")
    return token.strip()
