"""确定性规范 JSON 与摘要。

用于计算输入版本、参数摘要和结果摘要：同一语义数据无论字典/集合顺序、
Decimal 尾零或时区写法如何，都得到相同字节序列。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID


def _normalize_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("数值必须为有限 Decimal")
    if value == 0:
        return "0"
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def normalize(value: Any) -> Any:
    """转换为可稳定序列化的结构；拒绝无法确定表示的对象。"""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, Decimal):
        return _normalize_decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("浮点数必须为有限值")
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("时间必须包含时区")
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return normalize(value.value)
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [normalize(item) for item in value]
        return sorted(normalized, key=lambda item: canonical_json(item))
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("规范 JSON 的键必须是字符串")
            result[key] = normalize(item)
        return result
    if is_dataclass(value) and not isinstance(value, type):
        return normalize(asdict(value))
    raise ValueError(f"对象类型 {type(value).__name__} 不能用于规范计算输入")


def canonical_json(value: Any) -> str:
    return json.dumps(
        normalize(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(purpose: str, *values: Any) -> str:
    """对用途与一个或多个规范值生成稳定摘要。"""
    value: Any = values[0] if len(values) == 1 else list(values)
    payload = f"{purpose}\x1f{canonical_json(value)}"
    return "sha256:" + hashlib.sha256(payload.encode("utf8")).hexdigest()
