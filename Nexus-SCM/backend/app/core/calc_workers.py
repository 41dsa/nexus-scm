"""可复现的基准求解与预测工作函数（在隔离子进程中运行）。

这些实现是可替换的基准算法：仅处理纯数据，不读取数据库，不产生业务副作用。
后续页面任务可接入 OR-Tools / LightGBM 适配器，但仍通过相同隔离入口执行。
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any


def _decimal(value: Any, field_name: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"字段 {field_name} 缺失或类型无效，禁止按零处理")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"字段 {field_name} 不是有效数值") from exc
    if not number.is_finite():
        raise ValueError(f"字段 {field_name} 不是有限数值")
    return number


def _fixed(value: Decimal, digits: int = 6) -> str:
    quantum = Decimal(1).scaleb(-digits)
    text = format(value.quantize(quantum, rounding=ROUND_HALF_UP), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def baseline_priority_allocation(payload: dict[str, Any]) -> dict[str, Any]:
    """按优先级、交期、标识顺序分配有限能力；缺数量直接失败，不当零处理。"""
    capacity = _decimal(payload.get("capacity"), "capacity")
    if capacity < 0:
        raise ValueError("capacity 不能为负数")
    raw_demands = payload.get("demands")
    if not isinstance(raw_demands, list):
        raise ValueError("demands 必须是数组")
    demands: list[dict[str, Any]] = []
    for index, item in enumerate(raw_demands):
        if not isinstance(item, dict) or not item.get("id"):
            raise ValueError(f"第 {index + 1} 条需求缺少 id")
        qty = _decimal(item.get("qty"), f"demands[{index}].qty")
        if qty <= 0:
            raise ValueError(f"第 {index + 1} 条需求数量必须大于 0")
        priority = item.get("priority")
        if priority is None or isinstance(priority, bool):
            raise ValueError(f"第 {index + 1} 条需求缺少优先级")
        try:
            priority_number = int(priority)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"第 {index + 1} 条需求优先级无效") from exc
        due_day = item.get("due_day") or ""
        demands.append(
            {
                "id": str(item["id"]),
                "qty": qty,
                "priority": priority_number,
                "due_day": str(due_day),
            }
        )
    demands.sort(key=lambda item: (-item["priority"], item["due_day"], item["id"]))
    remaining = capacity
    allocations: list[dict[str, Any]] = []
    unmet: list[dict[str, Any]] = []
    for demand in demands:
        allocated = min(demand["qty"], remaining)
        if allocated > 0:
            allocations.append(
                {
                    "id": demand["id"],
                    "qty": _fixed(allocated),
                    "priority": demand["priority"],
                }
            )
            remaining -= allocated
        if allocated < demand["qty"]:
            unmet.append(
                {
                    "id": demand["id"],
                    "qty": _fixed(demand["qty"] - allocated),
                    "priority": demand["priority"],
                }
            )
    return {
        "status": "optimal" if not unmet else "partial",
        "allocations": allocations,
        "unmet": unmet,
        "remaining_capacity": _fixed(remaining),
    }


def baseline_moving_average_forecast(payload: dict[str, Any]) -> dict[str, Any]:
    """移动平均基线预测；样本不足或存在缺失值时不输出虚假精度。"""
    history = payload.get("history")
    if not isinstance(history, list):
        raise ValueError("history 必须是数组")
    window = payload.get("window", 3)
    horizon = payload.get("horizon", 1)
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        raise ValueError("window 必须为正整数")
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon <= 0:
        raise ValueError("horizon 必须为正整数")
    points: list[tuple[str, Decimal]] = []
    for index, item in enumerate(history):
        if not isinstance(item, dict) or not item.get("period"):
            raise ValueError(f"第 {index + 1} 条历史缺少 period")
        period = str(item["period"])
        if item.get("qty") is None:
            raise ValueError(f"历史期 {period} 缺少数量，禁止按零处理")
        points.append((period, _decimal(item["qty"], f"history[{index}].qty")))
    points.sort(key=lambda pair: pair[0])
    if len(points) < window:
        return {
            "status": "insufficient",
            "method": f"moving_average/{window}",
            "samples": len(points),
            "forecast": [],
            "reason": f"有效历史样本 {len(points)} 少于窗口 {window}，不输出虚假精度",
        }
    window_values = [qty for _, qty in points[-window:]]
    average = sum(window_values, Decimal(0)) / Decimal(window)
    return {
        "status": "ok",
        "method": f"moving_average/{window}",
        "samples": len(points),
        "forecast": [{"step": step + 1, "qty": _fixed(average)} for step in range(horizon)],
    }
