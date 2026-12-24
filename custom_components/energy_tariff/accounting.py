"""Price completed Recorder intervals, never the timestamp of a meter update."""

from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
import math
from pathlib import Path

from . import exports, ledger, plans

HOUR = timedelta(hours=1)


class Prices:
    """Cache only the active binary table, including during a multi-year replay."""

    def __init__(self, config, directory: Path):
        self.config = config
        self.directory = directory
        self.file = None
        self.table = None

    def export_at(self, local):
        version = plans.plan_at(self.config['exports'], local)
        if not version:
            return None
        if version['file'] != self.file:
            self.table = exports.load(self.directory, version['file'])
            self.file = version['file']
        return self.table.at(local)

    def current(self, local):
        plan = plans.plan_at(self.config['plans'], local)
        if plan is None:
            return {'next_change': plans.next_change(self.config['plans'], local)}
        rule = plans.rule_at(plan, local)
        change = plans.next_change(self.config['plans'], local)
        rates = self.export_at(local)
        data = {
            'plan': plan['name'], 'period': rule['name'], 'next_change': change,
            'import_price': rule.get('bundled', round(
                rule['delivery'] + rule['generation'] + plan['adjustment']
                + plan['non_bypassable'] + plan['generation_surcharge'], 9)),
        }
        if self.config.get('export_entity') and (
            rates is not None or plans.plan_at(self.config['exports'], local) is None
        ):
            data['export_price'] = round(sum(rates or ()) + plan['bonus'], 9)
        return data


def initial(config, tz):
    start = min(p['start'] for p in config['plans'])
    instant = datetime.combine(date.fromisoformat(start), datetime.min.time(), tz)
    if instant.utcoffset() % HOUR:
        raise ValueError('Hourly billing requires a time zone aligned with UTC hours')
    return {'next': int(instant.timestamp()), 'ledger': ledger.new_ledger(config),
            'missing': 0, 'first_missing': None}


def index_changes(rows):
    return {int(row['start']): row['change'] for row in rows
            if row.get('change') is not None and math.isfinite(row['change']) and row['change'] >= 0}


def book(prices, checkpoint, end, tz, rows):
    """Return a new checkpoint and hourly postings. A gap is explicitly provisional."""
    config = prices.config
    imported = index_changes(rows.get(config['import_entity'], ()))
    source = config.get('export_entity')
    exported = index_changes(rows.get(source, ())) if source else {}
    state = deepcopy(checkpoint)
    totals = state['ledger']
    days, postings = {}, []
    cursor = datetime.fromtimestamp(state['next'], UTC)
    while cursor < end:
        local = cursor.astimezone(tz)
        stamp = state['next']
        if local.hour == 0 and not local.fold:
            days[local.date().isoformat()] = deepcopy(state)
        plan = plans.plan_at(config['plans'], local)
        if plan is None:
            raise ValueError(f'No import plan for {local.isoformat()}')
        rates = prices.export_at(local) if source else None
        incoming = imported.get(stamp)
        outgoing = exported.get(stamp) if source else 0
        if incoming is None or outgoing is None or (
            source and rates is None and plans.plan_at(config['exports'], local) is not None
        ):
            state['missing'] += 1
            state['first_missing'] = state['first_missing'] or local.isoformat()
        ledger.apply(totals, config, local, plan, plans.rule_at(plan, local),
                     rates or (0, 0), incoming or 0, outgoing or 0)
        postings.append((cursor, totals['cost'], totals['value']))
        cursor += HOUR
        state['next'] = int(cursor.timestamp())
    return state, days, postings
