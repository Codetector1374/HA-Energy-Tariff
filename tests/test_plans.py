"""Calendar, validation and versioning tests for import schedules."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.energy_tariff.plans import (
    next_change,
    plan_at,
    rule_at,
    upsert_version,
    validate_plan,
)

ZONE = ZoneInfo("America/Los_Angeles")


def _rule(name="Flat", start="00:00", end="24:00", **fields):
    return {
        "name": name,
        "start": start,
        "end": end,
        "months": list(range(1, 13)),
        "days": list(range(8)),
        "delivery": 0.12,
        "generation": 0.08,
        **fields,
    }


@pytest.fixture
def plan():
    return {
        "name": "Test",
        "start": "2024-01-01",
        "holidays": [],
        "daily": 0,
        "monthly": 0,
        "adjustment": -0.01,
        "non_bypassable": 0.02,
        "tax_percent": 3,
        "generation_tax_percent": 1,
        "generation_surcharge": 0,
        "bonus": 0,
        "rules": [_rule()],
    }


def test_version_history(plan):
    today = date(2024, 2, 1)
    versions = upsert_version([], plan, today)
    for start in ("2023-12-31", "2024-01-01", "2024-02-01"):
        with pytest.raises(ValueError):
            upsert_version(versions, dict(plan, start=start), today)
    later = dict(plan, start="2024-05-01")
    earlier = dict(plan, start="2024-03-01")
    versions = upsert_version(versions, later, today)
    versions = upsert_version(versions, earlier, today)
    edited = dict(earlier, name="Edited")
    assert upsert_version(versions, edited, today) == [plan, edited, later]
    assert versions == [plan, earlier, later]
    midnight = datetime(2024, 3, 1, tzinfo=ZONE)
    assert plan_at(versions, midnight) == earlier
    assert next_change(versions, midnight) == datetime(2024, 5, 1, tzinfo=ZONE)
    assert next_change(versions, datetime(2024, 2, 29, 23, 59, tzinfo=ZONE)) == midnight


def test_export_versions():
    exports = [{"name": "Export", "start": "2024-07-01", "file": "export.csv"}]
    before = datetime(2024, 6, 30, 23, 59, tzinfo=ZONE)
    assert plan_at(exports, before) is None
    assert plan_at(exports, datetime(2024, 7, 1, tzinfo=ZONE)) == exports[0]


def test_flat_boundaries(plan):
    validate_plan(plan)
    before = datetime(2023, 12, 31, tzinfo=ZONE)
    first = datetime(2024, 1, 1, tzinfo=ZONE)
    assert next_change([], before) is None
    assert next_change([plan], before) == first
    assert next_change([plan], first) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"start": "2024-02-30"},
        {"holidays": ["20240501"]},
        {"name": " "},
        {"bonus": -1},
        {"adjustment": float("nan")},
        {"tax_percent": 101},
        {"rules": []},
        {"rules": [_rule(delivery=float("inf"))]},
        {"rules": [_rule(generation=-1)]},
        {"rules": [_rule(start="0:00")]},
        {"rules": [_rule(end="24:01")]},
        {"rules": [_rule(start="23:00", end="06:00")]},
        {"rules": [_rule(days=[0, 1, 2, 3, 4, 5, 6, 8])]},
        {"rules": [_rule(months=list(range(1, 12)))]},
        {"rules": [_rule(end="12:01"), _rule(start="12:00")]},
        {"rules": [_rule(end="11:59"), _rule(start="12:00")]},
    ],
)
def test_invalid_plan(plan, fields):
    with pytest.raises(ValueError):
        validate_plan(plan | fields)


def test_holidays_override_weekday(plan):
    plan["rules"] = [_rule(days=list(range(7)))]
    validate_plan(plan)
    plan["holidays"] = ["2024-12-25", "2024-07-04"]
    with pytest.raises(ValueError):
        validate_plan(plan)
    holiday = _rule("Holiday", days=[7], months=[7, 12])
    plan["rules"].append(holiday)
    validate_plan(plan)
    first = datetime(2024, 7, 4, tzinfo=ZONE)
    assert next_change([plan], datetime(2024, 1, 1, tzinfo=ZONE)) == first
    assert rule_at(plan, first) == holiday
    assert next_change([plan], first) == datetime(2024, 7, 5, tzinfo=ZONE)


def test_season_and_weekend(plan):
    plan["rules"] = [
        _rule("Winter", months=[1, 2, 3, 4, 5, 10, 11, 12]),
        _rule("Weekend", months=[6, 7, 8, 9], days=[5, 6]),
        _rule("Weekday", months=[6, 7, 8, 9], days=list(range(5))),
    ]
    validate_plan(plan)
    saturday = datetime(2024, 6, 1, tzinfo=ZONE)
    assert next_change([plan], datetime(2024, 1, 1, tzinfo=ZONE)) == saturday
    assert rule_at(plan, saturday)["name"] == "Weekend"
    assert next_change([plan], saturday) == datetime(2024, 6, 3, tzinfo=ZONE)


@pytest.mark.parametrize(
    ("boundary", "start_utc", "end_utc", "period"),
    [
        ("02:15", "2024-03-10T09:59", "2024-03-10T10:00", "Late"),
        ("03:15", "2024-03-10T09:59", "2024-03-10T10:15", "Late"),
        ("01:30", "2024-11-03T08:29", "2024-11-03T08:30", "Late"),
        ("01:30", "2024-11-03T08:30", "2024-11-03T09:00", "Early"),
        ("01:30", "2024-11-03T09:00", "2024-11-03T09:30", "Late"),
        ("02:15", "2024-11-03T08:59", "2024-11-03T10:15", "Late"),
    ],
)
def test_dst_change(plan, boundary, start_utc, end_utc, period):
    plan["rules"] = [_rule("Late", start=boundary), _rule("Early", end=boundary)]
    validate_plan(plan)
    start = datetime.fromisoformat(start_utc).replace(tzinfo=UTC).astimezone(ZONE)
    change = next_change([plan], start)
    assert change.astimezone(UTC) == datetime.fromisoformat(end_utc).replace(tzinfo=UTC)
    assert rule_at(plan, change)["name"] == period
