"""Incremental tariff accounting with JSON-safe, bounded billing state."""

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

_BANKS = ("delivery", "generation", "bonus")
_VARIABLE = ("adjustment", "non_bypassable", "generation_surcharge")
_CENT = Decimal("0.01")
_ZERO = Decimal(0)


def _money(amount: Decimal) -> Decimal:
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _number(value: float) -> Decimal:
    return Decimal(str(value))


def new_ledger(config: dict) -> dict:
    """Seed remaining credits once, not on subsequent configuration reloads."""
    ledger = {"cost": 0.0, "value": 0.0, "bill": 0.0, "cycle": None}
    for bank in _BANKS:
        ledger[f"{bank}_balance"] = float(_money(_number(config[f"opening_{bank}"])))
    return ledger


def _cycle_start(day: date, billing_day: int) -> str:
    if day.day < min(billing_day, monthrange(day.year, day.month)[1]):
        day = day.replace(day=1) - timedelta(days=1)
    return day.replace(day=min(billing_day, monthrange(day.year, day.month)[1])).isoformat()


def _add(lines: dict, key: str, amount: Decimal) -> None:
    lines[key] = float(_number(lines.get(key, 0)) + amount)


def _settle(ledger: dict) -> None:
    """Reapply credits from cycle opening so later exports can release bonus."""
    delivery = generation = other = _ZERO
    for lines in ledger["plans"].values():
        # Round once per TOU line per tariff version, never per meter sample.
        d = sum((_money(_number(v)) for v in lines["delivery"].values()), _ZERO)
        g = sum((_money(_number(v)) for v in lines["generation"].values()), _ZERO)
        fees = sum(
            _money(_number(lines[key]))
            for key in ("daily", "monthly", "adjustment", "non_bypassable")
        )
        delivery += d
        other += fees + _money((d + fees) * _number(lines["tax_percent"]) / 100)
        taxable = g
        if lines["net_generation_tax"]:
            taxable = max(_ZERO, g - _money(_number(lines["generation_credit"])))
        generation += (
            g
            + _money(taxable * _number(lines["generation_tax_percent"]) / 100)
            + _money(_number(lines["generation_surcharge"]))
        )

    def offset(bank: str, charges: Decimal) -> Decimal:
        available = _number(ledger["opening"][bank]) + _money(_number(ledger["earned"][bank]))
        used = min(available, max(_ZERO, charges))
        ledger[f"{bank}_balance"] = float(available - used)
        return charges - used

    due = other + offset("delivery", delivery) + offset("generation", generation)
    ledger["bill"] = float(max(_ZERO, offset("bonus", due)))


def apply(
    ledger: dict,
    config: dict,
    local_datetime: datetime,
    plan: dict,
    rule: dict,
    export_rates: tuple[float, float],
    import_kwh: float,
    export_kwh: float,
) -> None:
    """Post chronological deltas; call at least once per local day, even if idle.

    Lifetime gross counters exclude fixed fees, percentage taxes and settlement.
    Only the active cycle's unrounded lines are needed to update the estimate.
    """
    day = local_datetime.date()
    cycle = _cycle_start(day, config["billing_day"])
    new_cycle = ledger["cycle"] != cycle
    if new_cycle:
        ledger.update(
            cycle=cycle,
            day=None,
            opening={bank: ledger[f"{bank}_balance"] for bank in _BANKS},
            earned=dict.fromkeys(_BANKS, 0.0),
            plans={},
        )

    if plan["start"] not in ledger["plans"]:
        ledger["plans"][plan["start"]] = {
            "delivery": {},
            "generation": {},
            "daily": 0.0,
            "monthly": float(plan["monthly"]) if new_cycle else 0.0,
            "tax_percent": float(plan["tax_percent"]),
            "generation_tax_percent": float(plan["generation_tax_percent"]),
            "net_generation_tax": plan.get("net_generation_tax", False),
            "generation_credit": 0.0,
            **dict.fromkeys(_VARIABLE, 0.0),
        }
    lines = ledger["plans"][plan["start"]]
    if ledger["day"] != day.isoformat():
        ledger["day"] = day.isoformat()
        _add(lines, "daily", _number(plan["daily"]))
    elif not import_kwh and not export_kwh:
        return

    if import_kwh:
        imported = _number(import_kwh)
        cost = _ZERO
        for component in ("delivery", "generation"):
            rate = rule[component]
            amount = imported * _number(rate)
            # Combine split windows with the same period label and unit price.
            _add(lines[component], f"{rule['name']}:{rate}", amount)
            cost += amount
        for component in _VARIABLE:
            amount = imported * _number(plan[component])
            _add(lines, component, amount)
            cost += amount
        # A bundled quote replaces only the gross dashboard price, never bill lines.
        if "bundled" in rule:
            cost = imported * _number(rule["bundled"])
        _add(ledger, "cost", cost)

    if export_kwh:
        exported = _number(export_kwh)
        value = _ZERO
        for bank, rate in zip(_BANKS, (*export_rates, plan["bonus"]), strict=True):
            amount = exported * _number(rate)
            _add(ledger["earned"], bank, amount)
            if bank == "generation":
                _add(lines, "generation_credit", amount)
            value += amount
        _add(ledger, "value", value)

    _settle(ledger)
