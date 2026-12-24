"""Recorder-backed hourly billing with explicit, bounded replay."""

import asyncio
from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path

from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_add_external_statistics, statistics_during_period
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.recorder import get_instance
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .accounting import HOUR, Prices, book, initial
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class TariffCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN)
        self.settings = entry.data
        self.prices = Prices(entry.data, Path(hass.config.path(DOMAIN)))
        key = f'{DOMAIN}.{entry.entry_id}'
        self.store = Store(hass, 1, key)
        self.snapshots = Store(hass, 1, f'{key}.days')
        self.lock = asyncio.Lock()
        self.ids = {key: f'{DOMAIN}:{entry.entry_id.lower()}_{key}' for key in ('cost', 'value')}
        self.state = None
        self.closed = False

    async def start(self):
        self.tz = await dt_util.async_get_time_zone(self.hass.config.time_zone)
        self.state = await self.store.async_load()
        if not self.state or not self.state['ledger']['cycle']:
            self.state = initial(self.settings, self.tz)
        await self.async_config_entry_first_refresh()
        # Prices change at :00. Recorder usually commits the previous hour at :10 seconds.
        self.config_entry.async_on_unload(async_track_utc_time_change(
            self.hass, self._tick, minute=[0, 1, 5], second=0))

    async def _tick(self, now):
        if now.minute == 5 and self.state['next'] >= now.replace(minute=0, second=0, microsecond=0).timestamp():
            return
        await self.async_refresh()

    async def _async_update_data(self):
        async with self.lock:
            if self.closed:
                return self.data
            now = dt_util.utcnow()
            try:
                # Do not consume a partially committed statistics interval at the boundary.
                end = now.replace(minute=0, second=0, microsecond=0)
                if now.minute == 0 and now.second < 45:
                    end -= HOUR
                if 'replay_from' in self.state:
                    await self._resume_replay()
                await self._post(self.state, end)
                return await self._values(now)
            except (ValueError, OSError) as exc:
                raise UpdateFailed(str(exc)) from exc

    async def _values(self, now):
        data = await self.hass.async_add_executor_job(self.prices.current, now.astimezone(self.tz))
        totals = self.state['ledger']
        data.update(totals, missing=self.state['missing'], first_missing=self.state['first_missing'],
                    historical_missing=self.state.get('historical_missing'),
                    net=round(totals['cost'] - totals['value'], 9))
        if totals['cycle']:
            data['through'] = datetime.fromtimestamp(self.state['next'], UTC)
        return data

    async def recalculate(self, start, imports, exports, extend):
        async with self.lock:
            if self.closed:
                raise ValueError('Entry is unloading')
            if start.isoformat() < self.settings['plans'][0]['start']:
                await self._backfill(start, imports, exports, extend)
                return
            if imports or exports or extend:
                raise ValueError('Historical meter and export overrides require a pre-checkpoint date')
            days = await self.snapshots.async_load() or {}
            if start.isoformat() not in days:
                raise ValueError('Choose a date within the recorded billing history')
            # Later balances depend on this date. Never stop with stale downstream credits.
            if 'replay_from' in self.state:
                raise ValueError('A prior replay must finish before starting another')
            # Persist intent before the first write so interruption cannot silently leave
            # new hourly rows paired with old running totals. Recorder upserts by hour.
            self.state = {**self.state, 'replay_from': days[start.isoformat()]}
            await self.store.async_save(self.state)
            await self._resume_replay()
            self.async_set_updated_data(await self._values(dt_util.utcnow()))

    async def _backfill(self, start, imports, exports, extend):
        plans = self.settings.get('historical_plans', [])
        if not plans or plans[0]['start'] != start.isoformat():
            raise ValueError('Start at the earliest saved historical plan')
        settings = dict(self.settings, plans=plans)
        if extend:
            if not settings['exports']:
                raise ValueError('No export table available')
            first, *rest = settings['exports']
            settings['exports'] = [dict(first, start=min(first['start'], start.isoformat())), *rest]
        sources = {settings['import_entity']: imports}
        if meter := settings.get('export_entity'):
            sources[meter] = exports
        elif exports:
            raise ValueError('No export meter configured')
        ids = set(sources)
        for previous in sources.values():
            if ids.intersection(previous):
                raise ValueError('A meter cannot be assigned twice')
            ids.update(previous)
        prices = Prices(settings, self.prices.directory)
        state = initial(settings, self.tz)
        cursor = datetime.fromtimestamp(state['next'], UTC)
        end = datetime.fromtimestamp(initial(self.settings, self.tz)['next'], UTC)
        recorder = get_instance(self.hass)
        # State is the original live counter. Only the Recorder sum includes
        # pre-checkpoint consumption. Using state makes repeat backfills idempotent.
        live = await recorder.async_add_executor_job(
            statistics_during_period, self.hass, end, datetime.fromtimestamp(self.state['next'], UTC),
            set(self.ids.values()), 'hour', None, {'state'})
        if any(len(live.get(sid, ())) != (self.state['next'] - end.timestamp()) // 3600
               or any(r.get('state') is None for r in live.get(sid, ())) for sid in self.ids.values()):
            raise ValueError('Cannot rebase incomplete live hourly cost statistics')
        begin = cursor
        while begin < end:
            stop = min(begin + timedelta(days=31), end)
            raw = await recorder.async_add_executor_job(
                statistics_during_period, self.hass, begin, stop, ids, 'hour', {'energy': 'kWh'}, {'change'})
            rows = {}
            for current, previous in sources.items():
                selection = {}
                for sensor in [current, *previous]:
                    for row in raw.get(sensor, ()):
                        selection.setdefault(row['start'], row)
                rows[current] = selection.values()
            state, _, postings = await self.hass.async_add_executor_job(
                book, prices, state, stop, self.tz, rows)
            for i, key in enumerate(self.ids, 1):
                stats = [{'start': row[0], 'state': row[i], 'sum': row[i]} for row in postings]
                if begin == cursor:
                    stats.insert(0, {'start': begin - HOUR, 'state': 0, 'sum': 0})
                self._publish(key, stats)
            await recorder.async_block_till_done()
            begin = stop
        offsets = {key: state['ledger'][key] for key in self.ids}
        for key, sid in self.ids.items():
            if live.get(sid):
                self._publish(key, [
                    {'start': datetime.fromtimestamp(row['start'], UTC), 'state': row['state'],
                     'sum': row['state'] + offsets[key]} for row in live[sid]
                ])
        await recorder.async_block_till_done()
        self.state = dict(self.state, historical_missing=state['missing'], offsets=offsets)
        await self.store.async_save(self.state)
        self.async_set_updated_data(await self._values(dt_util.utcnow()))

    def _publish(self, key, stats):
        label = 'Import cost' if key == 'cost' else 'Export value'
        async_add_external_statistics(self.hass, {
            'statistic_id': self.ids[key], 'source': DOMAIN, 'name': f'{self.config_entry.title} {label}',
            'unit_of_measurement': 'USD', 'unit_class': None,
            'mean_type': StatisticMeanType.NONE, 'has_sum': True,
        }, stats)

    async def _resume_replay(self):
        end = datetime.fromtimestamp(self.state['next'], UTC)
        await self._post(self.state['replay_from'], end, replay=True)

    async def _post(self, checkpoint, end, replay=False):
        start = datetime.fromtimestamp(checkpoint['next'], UTC)
        if start >= end:
            return
        recorder = get_instance(self.hass)
        ids = {self.settings['import_entity']}
        if source := self.settings.get('export_entity'):
            ids.add(source)
        while start < end:
            stop = min(end, start + timedelta(days=31))
            rows = await recorder.async_add_executor_job(
                statistics_during_period, self.hass, start, stop, ids, 'hour', {'energy': 'kWh'}, {'change'})
            delayed = False
            if not replay and stop == end:
                latest = (stop - HOUR).timestamp()
                if any(not rows.get(s) or rows[s][-1]['start'] < latest for s in ids):
                    # Leave the newest hour open for a delayed Recorder commit.
                    delayed = True
                    stop -= HOUR
                    if stop <= start:
                        return
            state, days, postings = await self.hass.async_add_executor_job(
                book, self.prices, checkpoint, stop, self.tz, rows)
            for field in ('offsets', 'historical_missing'):
                if field in self.state:
                    state[field] = self.state[field]
            for index, key in enumerate(self.ids, 1):
                offset = state.get('offsets', {}).get(key, 0)
                stats = [{'start': row[0], 'state': row[index], 'sum': row[index] + offset}
                         for row in postings]
                if not checkpoint['ledger']['cycle'] and 'offsets' not in state:
                    stats.insert(0, {'start': start - HOUR, 'state': 0, 'sum': 0})
                self._publish(key, stats)
            await recorder.async_block_till_done()
            if days:
                history = await self.snapshots.async_load() or {}
                history.update(days)
                await self.snapshots.async_save(history)
            checkpoint = state
            start = stop
            if not replay or stop == end:
                await self.store.async_save(state)
                self.state = state
            if delayed:
                return
