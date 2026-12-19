"""计算与指标框架的领域错误。

继承 DomainError，后续由页面接口调用时可直接转换为契约 Problem。
"""

from __future__ import annotations

from app.core.errors import DomainError


class CalcError(DomainError):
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


class CalcInputError(CalcError):
    """计算输入缺失、不支持或口径冲突。"""


class SnapshotNotSealed(CalcInputError):
    pass


class MissingUnitConversion(CalcInputError):
    def __init__(self, material_id: str, uom: str) -> None:
        super().__init__(f"物料 {material_id} 的单位 {uom} 在计算截止时刻无有效换算", field="uom")


class MissingFxRate(CalcInputError):
    def __init__(self, currency: str, target: str, on_date: object) -> None:
        super().__init__(f"缺少 {currency}->{target} 在 {on_date} 的有效锁定汇率", field="currency")


class IsolationError(CalcError):
    """隔离计算子进程失败。"""


class IsolationTimeout(IsolationError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="UNAVAILABLE", status_code=503, retryable=True)


class IsolationCancelled(IsolationError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONFLICT", status_code=409)


class IsolatedWorkerError(IsolationError):
    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(f"隔离计算失败（{error_type}）：{message}")
        self.error_type = error_type
        self.worker_message = message
