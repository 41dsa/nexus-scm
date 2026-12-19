"""AI 网关领域错误。"""

from __future__ import annotations

from app.core.errors import DomainError


class AiError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "RULE_FAILED",
        status_code: int = 422,
        retryable: bool = False,
        field: str | None = None,
    ) -> None:
        super().__init__(status_code, code, message, retryable=retryable, field=field)


class AiInputError(AiError):
    """请求或配置参数无效。"""


class AiAuthorizationError(AiError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="DENIED", status_code=403)


class ModelUnavailableError(AiError):
    """模型提供方不可用，应降级到规则或原单查询。"""

    def __init__(self, message: str = "模型服务暂不可用") -> None:
        super().__init__(message, code="UNAVAILABLE", status_code=503, retryable=True)


class BudgetExceededError(AiError):
    """费用熔断触发。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONFLICT", status_code=409)
