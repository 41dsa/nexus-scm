"""工厂日历：按节点时区、工作日、节假日与工作窗口计算工作分钟。

日历编码约定（来自 logi.site.calendar / plan.capacity.calendar）：
- D / 5D：周一至周五；
- 6D：周一至周六；
- 7D：每天；
- W:1,2,3（ISO 周几，1=周一，7=周日）：自定义工作日；
- 可追加 @HH:MM-HH:MM[,HH:MM-HH:MM] 指定工作窗口；
默认工作窗口为 08:00-12:00、13:00-17:00（每日 480 工作分钟）。
节假日由经批准的工厂日历配置传入，显式纳入计算输入版本。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.calc_errors import CalcInputError

DEFAULT_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(8, 0), time(12, 0)),
    (time(13, 0), time(17, 0)),
)


@dataclass(frozen=True)
class CalendarSpec:
    code: str
    zone: str
    workdays: frozenset[int]
    windows: tuple[tuple[time, time], ...]
    holidays: frozenset[date]


def _parse_holiday(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise CalcInputError(f"节假日日期格式错误：{value}") from exc
    raise CalcInputError(f"节假日日期类型不支持：{type(value).__name__}")


def _parse_windows(text: str) -> tuple[tuple[time, time], ...]:
    windows: list[tuple[time, time]] = []
    for chunk in text.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" not in chunk:
            raise CalcInputError(f"工作窗口格式错误：{chunk}")
        start_text, _, end_text = chunk.partition("-")
        try:
            start = time.fromisoformat(start_text.strip())
            end = time.fromisoformat(end_text.strip())
        except ValueError as exc:
            raise CalcInputError(f"工作窗口时间格式错误：{chunk}") from exc
        if start >= end:
            raise CalcInputError(f"工作窗口起止必须递增：{chunk}")
        windows.append((start, end))
    if not windows:
        raise CalcInputError("工作窗口不能为空")
    return tuple(sorted(windows))


def parse_calendar_spec(
    code: str,
    zone: str,
    *,
    holidays: Iterable[date | datetime | str] = (),
) -> CalendarSpec:
    raw = code.strip().upper()
    if not raw:
        raise CalcInputError("日历编码不能为空", field="calendar")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise CalcInputError(f"节点时区无效：{zone}", field="zone") from exc

    day_part, _, window_part = raw.partition("@")
    day_part = day_part.strip()
    if day_part in {"D", "5D"}:
        workdays = frozenset(range(0, 5))
    elif day_part == "6D":
        workdays = frozenset(range(0, 6))
    elif day_part == "7D":
        workdays = frozenset(range(0, 7))
    elif day_part.startswith("W:"):
        numbers: set[int] = set()
        for token in day_part[2:].split(","):
            token = token.strip()
            if not token:
                continue
            if "-" in token:
                left, _, right = token.partition("-")
                try:
                    start_no, end_no = int(left), int(right)
                except ValueError as exc:
                    raise CalcInputError(f"日历工作日格式错误：{code}") from exc
                if not (1 <= start_no <= end_no <= 7):
                    raise CalcInputError(f"日历工作日超出范围：{code}")
                numbers.update(range(start_no - 1, end_no))
            else:
                try:
                    number = int(token)
                except ValueError as exc:
                    raise CalcInputError(f"日历工作日格式错误：{code}") from exc
                if not 1 <= number <= 7:
                    raise CalcInputError(f"日历工作日超出范围：{code}")
                numbers.add(number - 1)
        if not numbers:
            raise CalcInputError(f"日历工作日不能为空：{code}")
        workdays = frozenset(numbers)
    else:
        raise CalcInputError(f"不支持的日历编码：{code}", field="calendar")

    windows = _parse_windows(window_part) if window_part else DEFAULT_WINDOWS
    holiday_set = frozenset(_parse_holiday(item) for item in holidays)
    return CalendarSpec(
        code=code,
        zone=zone,
        workdays=workdays,
        windows=windows,
        holidays=holiday_set,
    )


class FactoryCalendar:
    """某一履约节点在时区与节假日约束下的工厂日历。"""

    def __init__(self, spec: CalendarSpec) -> None:
        self.spec = spec
        self.tz = ZoneInfo(spec.zone)

    @classmethod
    def from_code(
        cls,
        code: str,
        zone: str,
        *,
        holidays: Iterable[date | datetime | str] = (),
    ) -> FactoryCalendar:
        return cls(parse_calendar_spec(code, zone, holidays=holidays))

    @classmethod
    def from_basis(cls, entry: Mapping[str, object]) -> FactoryCalendar:
        return cls(
            parse_calendar_spec(
                str(entry.get("calendar", "")),
                str(entry.get("zone", "")),
                holidays=entry.get("holidays", ()),  # type: ignore[arg-type]
            )
        )

    def _local(self, moment: datetime) -> datetime:
        if moment.tzinfo is None:
            raise CalcInputError("日历计算时间必须包含时区")
        return moment.astimezone(self.tz)

    def is_working_day(self, day: date) -> bool:
        return day.weekday() in self.spec.workdays and day not in self.spec.holidays

    def _day_windows(self, day: date) -> list[tuple[datetime, datetime]]:
        if not self.is_working_day(day):
            return []
        return [
            (
                datetime.combine(day, start, tzinfo=self.tz),
                datetime.combine(day, end, tzinfo=self.tz),
            )
            for start, end in self.spec.windows
        ]

    def working_minutes_between(self, start: datetime, end: datetime) -> int:
        start_local = self._local(start)
        end_local = self._local(end)
        if end_local <= start_local:
            return 0
        total_seconds = 0.0
        day = start_local.date()
        last_day = end_local.date()
        while day <= last_day:
            for window_start, window_end in self._day_windows(day):
                overlap_start = max(window_start, start_local)
                overlap_end = min(window_end, end_local)
                if overlap_end > overlap_start:
                    total_seconds += (overlap_end - overlap_start).total_seconds()
            day += timedelta(days=1)
        return int(total_seconds // 60)

    def add_working_minutes(self, start: datetime, minutes: int | float) -> datetime:
        if minutes < 0:
            raise CalcInputError("工作分钟数不能为负数")
        current = self._local(start)
        remaining_seconds = float(minutes) * 60.0
        if remaining_seconds == 0:
            return current
        day = current.date()
        max_days = 366 * 200
        for _ in range(max_days):
            for window_start, window_end in self._day_windows(day):
                cursor = max(window_start, current) if day == current.date() else window_start
                if cursor >= window_end:
                    continue
                available = (window_end - cursor).total_seconds()
                if remaining_seconds <= available:
                    return cursor + timedelta(seconds=remaining_seconds)
                remaining_seconds -= available
            day += timedelta(days=1)
        raise CalcInputError("工作分钟数超出可计算日历范围")
