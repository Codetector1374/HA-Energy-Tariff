"""Billing examples using synthetic prices and meter deltas."""

from datetime import datetime
import json
from zoneinfo import ZoneInfo

import pytest

from custom_components.energy_tariff.ledger import apply, new_ledger

_CONFIG = {
    "billing_day": 31,
    "opening_delivery": 0.0,
    "opening_generation": 0.0,
    "opening_bonus": 0.0,
}
_PLAN = {
    "start": "2024-01-01",
    "daily": 0.0,
    "monthly": 0.0,
    "adjustment": 0.0,
    "non_bypassable": 0.0,
    "generation_surcharge": 0.0,
    "tax_percent": 0.0,
    "generation_tax_percent": 0.0,
    "bonus": 0.0,
}
_RULE = {"name": "Standard", "delivery": 0.2, "generation": 0.1}
_NO_EXPORT = (0.0, 0.0)


@pytest.mark.parametrize("price", [0, 0.25, 0.9])
def test_bundled_price_never_changes_credit_settlement(price):
    plan = dict(_PLAN, daily=1, adjustment=0.02, non_bypassable=0.01, bonus=0.05)
    original = new_ledger(_CONFIG)
    quoted = new_ledger(_CONFIG)
    for ledger, rule in [(original, _RULE), (quoted, dict(_RULE, bundled=price))]:
        apply(ledger, _CONFIG, datetime(2026, 3, 1), plan, rule, (0.4, 0.2), 10, 10)
    assert quoted.pop("cost") == price * 10
    assert original.pop("cost") == 3.3
    assert original == quoted
    assert quoted["bill"] == 0.8


def test_version_change_and_restart() -> None:
    ledger = new_ledger(_CONFIG)
    early = dict(_PLAN, daily=0.4, monthly=2.0, tax_percent=10.0, bonus=0.01)
    later = dict(_PLAN, start="2024-02-05", daily=0.7, monthly=9.0, bonus=0.02)
    apply(ledger, _CONFIG, datetime(2024, 2, 4), early, _RULE, (0.01, 0.03), 10, 1)
    assert ledger["bill"] == 5.79  # 3 + 2.40 + 0.44 - 0.05
    ledger = json.loads(json.dumps(ledger))
    rule = dict(_RULE, delivery=0.5)
    apply(ledger, _CONFIG, datetime(2024, 2, 5), later, rule, (0.03, 0.05), 10, 1)
    assert ledger["cost"] == 9.0
    assert ledger["value"] == 0.15
    assert ledger["bill"] == 12.39  # + 6 + 0.70 - 0.10, no second monthly fee
    apply(ledger, _CONFIG, datetime(2024, 2, 29), later, rule, _NO_EXPORT, 0, 0)
    assert ledger["bill"] == 9.7
    assert ledger["cost"] == 9.0
    assert ledger["value"] == 0.15


@pytest.mark.parametrize("exports_first", [False, True])
def test_restricted_banks_then_bonus_and_carry(exports_first: bool) -> None:
    config = dict(_CONFIG, opening_bonus=2.5, opening_generation=0.1)
    plan = dict(
        _PLAN, daily=1.0, adjustment=0.05, non_bypassable=0.05,
        generation_surcharge=0.02, tax_percent=10.0, generation_tax_percent=10.0,
    )
    ledger = new_ledger(config)
    deltas = [(10, 0), (0, 10)]
    if exports_first:
        deltas.reverse()
    for hour, (imports, exports) in enumerate(deltas):
        apply(ledger, config, datetime(2024, 2, 28, hour), plan, _RULE,
              (0.5, 0.2), imports, exports)
    # Delivery covers $2, generation covers $1 + $0.10 tax + $0.20 surcharge.
    # Only bonus covers the remaining $2 fees and $0.40 delivery tax.
    assert ledger["cost"] == 4.2
    assert ledger["value"] == 7.0
    assert ledger["delivery_balance"] == 3.0
    assert ledger["generation_balance"] == 0.8
    assert ledger["bonus_balance"] == 0.1
    assert ledger["bill"] == 0.0
    apply(ledger, config, datetime(2024, 2, 29), plan, _RULE, _NO_EXPORT, 10, 0)
    assert ledger["bill"] == 2.8  # 2.40 + 0.50 uncovered generation - 0.10 bonus
    assert ledger["delivery_balance"] == 1.0
    assert ledger["generation_balance"] == ledger["bonus_balance"] == 0.0
    apply(ledger, config, datetime(2024, 3, 1), plan, _RULE, _NO_EXPORT, 0, 0)
    assert ledger["bill"] == 3.9  # Still in the February 29 cycle.


def test_tax_on_net_generation_excludes_old_credit_and_surcharge() -> None:
    config = dict(_CONFIG, opening_generation=20)
    plan = dict(_PLAN, generation_tax_percent=5, net_generation_tax=True,
                generation_surcharge=0.01)
    ledger = new_ledger(config)
    apply(ledger, config, datetime(2026, 1, 1), plan, _RULE, (0, 0.20), 100, 10)
    # Generation $10 minus new exports $2: $0.40 tax, plus $1 untaxed surcharge.
    assert ledger["generation_balance"] == 10.60
    assert ledger["bill"] == 20


def test_half_cent_rounding_per_period_not_per_update() -> None:
    ledger = new_ledger(_CONFIG)
    plan = dict(_PLAN, daily=0.0025)
    for day in (1, 2):
        for name in ("A", "B"):
            rule = dict(_RULE, name=name, delivery=0.005, generation=0.005)
            apply(ledger, _CONFIG, datetime(2025, 2, day), plan, rule, (0.001, 0), 0.5, 1)
    assert ledger["bill"] == 0.05  # Four half-cent lines and one half-cent daily total.
    assert ledger["cost"] == 0.02
    assert ledger["value"] == 0.004


def test_local_day_once_across_fall_back_and_short_month_rollover() -> None:
    ledger = new_ledger(_CONFIG)
    plan = dict(_PLAN, daily=1.0, monthly=5.0)
    zone = ZoneInfo("America/New_York")
    for fold in (0, 1):
        when = datetime(2024, 11, 3, 1, tzinfo=zone, fold=fold)
        apply(ledger, _CONFIG, when, plan, _RULE, _NO_EXPORT, 1, 0)
    assert ledger["bill"] == 6.6
    apply(ledger, _CONFIG, datetime(2024, 11, 30, tzinfo=zone), plan, _RULE, _NO_EXPORT, 0, 0)
    assert ledger["bill"] == 6.0
