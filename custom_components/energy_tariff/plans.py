"""Versioned import tariffs evaluated in the meter's local time zone."""

from bisect import bisect_right
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from operator import itemgetter
import re

_START = itemgetter("start")
_DAY = timedelta(days=1)
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _date(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Expected YYYY-MM-DD")
    return parsed


def _name(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A name is required")


def _amounts(data: dict, *keys: str) -> None:
    for key in keys:
        value = data[key]
        if type(value) not in (float, int) or not isfinite(value):
            raise ValueError(f"Invalid amount: {key}")
        if value < 0 and key != "adjustment":
            raise ValueError(f"Negative amount: {key}")
        if key.endswith("_percent") and value > 100:
            raise ValueError(f"Invalid percentage: {key}")


def _selection(values: list[int], allowed: range) -> None:
    if not isinstance(values, list) or not values or any(
        type(value) is not int or value not in allowed for value in values
    ):
        raise ValueError("Invalid month or day selection")


def validate_plan(plan: dict) -> None:
    """Require exactly one price for each applicable minute, including holidays."""
    try:
        _name(plan["name"])
        _date(plan["start"])
        _amounts(
            plan, "daily", "monthly", "adjustment", "non_bypassable", "tax_percent",
            "generation_tax_percent", "generation_surcharge", "bonus",
        )
        if not isinstance(plan["holidays"], list) or not isinstance(plan["rules"], list):
            raise ValueError("Expected lists of holidays and rules")
        holiday_months = {_date(day).month for day in plan["holidays"]}
        # Sorted half-open ranges must tile each applicable day without gaps.
        ends = {(month, day): "00:00" for month in range(1, 13) for day in range(7)}
        for month in holiday_months:
            ends[month, 7] = "00:00"
        for rule in sorted(plan["rules"], key=_START):
            _name(rule["name"])
            _amounts(rule, "delivery", "generation")
            if "bundled" in rule:
                _amounts(rule, "bundled")
            _selection(rule["months"], range(1, 13))
            _selection(rule["days"], range(8))
            start, end = rule["start"], rule["end"]
            if not _CLOCK.fullmatch(start) or not (
                end == "24:00" or _CLOCK.fullmatch(end)
            ) or start >= end:
                raise ValueError("Invalid time range; split overnight periods at midnight")
            for month in rule["months"]:
                for day in rule["days"]:
                    if (month, day) not in ends:
                        continue
                    if ends[month, day] != start:
                        raise ValueError(f"Gap or overlap in month {month}, day {day} at {start}")
                    ends[month, day] = end
        if any(end != "24:00" for end in ends.values()):
            raise ValueError("Incomplete tariff coverage")
    except (TypeError, KeyError, OverflowError) as err:
        raise ValueError("Malformed tariff plan") from err


def upsert_version(versions: list[dict], version: dict, today: date) -> list[dict]:
    """Seed history once, then only insert or replace future versions."""
    try:
        start = _date(version["start"])
    except (TypeError, KeyError) as err:
        raise ValueError("Missing effective date") from err
    if versions and start <= today:
        raise ValueError("Current and past rates cannot be changed")
    updated = [item for item in versions if item["start"] != version["start"]]
    updated.append(version)
    updated.sort(key=_START)
    return updated


def plan_at(plans: list[dict], local_datetime: datetime) -> dict | None:
    """Find the effective import or export version in start-date order."""
    index = bisect_right(plans, local_datetime.date().isoformat(), key=_START)
    return plans[index - 1] if index else None


def _day(plan: dict, day: date) -> int:
    if plan["holidays"] and day.isoformat() in plan["holidays"]:
        return 7
    return day.weekday()


def rule_at(plan: dict, local_datetime: datetime) -> dict:
    """Resolve a minute using local wall time (including both folds)."""
    day = _day(plan, local_datetime.date())
    clock = f"{local_datetime.hour:02}:{local_datetime.minute:02}"
    for rule in plan["rules"]:
        if (
            rule["start"] <= clock < rule["end"]
            and local_datetime.month in rule["months"]
            and day in rule["days"]
        ):
            return rule
    raise ValueError("No matching tariff period")


def _transition(before: datetime, after: datetime) -> datetime:
    """Find the first real second with a different offset, on the UTC timeline."""
    zone = before.tzinfo
    offset = before.utcoffset()
    low = int(before.timestamp())
    high = int(after.timestamp())
    while high - low > 1:
        mid = (low + high) // 2
        if datetime.fromtimestamp(mid, zone).utcoffset() == offset:
            low = mid
        else:
            high = mid
    return datetime.fromtimestamp(high, zone)


def _midnight(day: date, local: datetime) -> datetime:
    midnight = datetime.combine(day, time.min, local.tzinfo)
    actual = midnight.astimezone(UTC).astimezone(local.tzinfo)
    if actual != midnight:  # Some zones skip midnight during a forward jump.
        before = midnight.replace(fold=1).astimezone(UTC).astimezone(local.tzinfo)
        return _transition(before, actual)
    return midnight


def next_change(plans: list[dict], local_datetime: datetime) -> datetime | None:
    """Return the next period or version boundary strictly after this instant."""
    local = local_datetime
    index = bisect_right(plans, local.date().isoformat(), key=_START)
    future = _date(plans[index]["start"]) if index < len(plans) else None
    if not index:
        return _midnight(future, local) if future else None
    plan = plans[index - 1]
    rule = rule_at(plan, local)
    if rule["start"] == "00:00" and rule["end"] == "24:00":
        months, days = rule["months"], rule["days"]
        if len(months) == 12 and all(day in days for day in range(7)):
            if 7 not in days:
                for holiday in plan["holidays"]:
                    day = _date(holiday)
                    if local.date() < day and (future is None or day < future):
                        future = day
            return _midnight(future, local) if future else None
        day = local.date() + _DAY
        while day != future and day.month in months and _day(plan, day) in days:
            day += _DAY
        return _midnight(day, local)

    while True:
        if rule["end"] == "24:00":
            end = _midnight(local.date() + _DAY, local)
        else:
            end = datetime.combine(local.date(), time.fromisoformat(rule["end"]), local.tzinfo)
            if end.timestamp() <= local.timestamp():
                end = end.replace(fold=1)
        # A clock change can skip a boundary or move back into an earlier rule.
        # Re-evaluate even if the jump itself leaves the current price unchanged.
        actual = end.astimezone(UTC).astimezone(local.tzinfo)
        if actual.utcoffset() == local.utcoffset():
            return actual
        local = _transition(local, actual)
        if (future and local.date() >= future) or rule_at(plan, local) is not rule:
            return local
