"""Run from the project root against a real isolated Home Assistant Core."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4

from homeassistant import bootstrap, loader
from homeassistant.components.file_upload import FileUploadData
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics, statistics_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance

DOMAIN = 'energy_tariff'
HOUR = timedelta(hours=1)


async def exercise(hass, directory):
    recorder = get_instance(hass)
    now = datetime.now(UTC)
    start = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    meters = ['sensor.purchased', 'sensor.sold']
    for sid, scale in zip(meters, [2, 1]):
        hass.states.async_set(sid, '100', {'unit_of_measurement': 'kWh', 'device_class': 'energy', 'state_class': 'total_increasing'})
        async_import_statistics(hass, {
            'source': 'recorder', 'statistic_id': sid, 'unit_class': 'energy',
            'unit_of_measurement': 'kWh', 'name': None, 'has_sum': True,
            'mean_type': StatisticMeanType.NONE,
        }, [{'start': start + (i - 1) * HOUR, 'state': i * scale, 'sum': i * scale} for i in range(50)])
    await recorder.async_block_till_done()
    manager = hass.config_entries
    form = await manager.flow.async_init(DOMAIN, context={'source': 'user'})
    assert form['step_id'] == 'user', form
    for data, step in [
        ({'name': 'Test tariff', 'import_entity': meters[0], 'export_entity': meters[1]}, 'plan'),
        ({'name': 'Winter', 'start': start.date().isoformat()}, 'period'),
        ({'name': 'Flat', 'delivery': 0.25}, 'schedule'),
        ({'next_step_id': 'save'}, None),
    ]:
        form = await manager.flow.async_configure(form['flow_id'], data)
        assert form.get('step_id') == step, form
    entry = form['result']
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED, entry.state
    await entry.runtime_data._post(entry.runtime_data.state, now.replace(minute=0, second=0, microsecond=0))
    hours = (now - start) // HOUR
    assert entry.runtime_data.state['ledger']['cost'] == hours * 0.5
    future = (now.date() + timedelta(days=2)).isoformat()
    for action, version, price in [('clone', start.date().isoformat(), 0.4), ('edit', future, 0.6)]:
        options = await manager.options.async_init(entry.entry_id)
        for payload in [
            {'next_step_id': action}, {'version': version}, {'name': 'New', 'start': future},
            {'next_step_id': 'change'}, {'period': '0'}, {'name': 'Flat', 'delivery': price},
            {'next_step_id': 'save'},
        ]:
            options = await manager.options.async_configure(options['flow_id'], payload)
        await hass.async_block_till_done()
        assert options['type'] == 'create_entry', options
        assert entry.data['plans'][1]['rules'][0]['delivery'] == price
        assert entry.runtime_data.data['import_price'] == 0.25
        assert entry.runtime_data.data['cost'] == hours * 0.5
    upload = FileUploadData(directory, {})
    hass.data['file_upload'] = upload
    for effective, rate in [(start.date().isoformat(), 0.1), (future, 0.2), (future, 0.3)]:
        file_id = uuid4().hex
        upload.files[file_id] = 'rates.csv'
        await hass.async_add_executor_job(upload.file_dir(file_id).mkdir)
        csv = 'timestamp,price\n' + ''.join(f'{(start+i*HOUR).isoformat()},{rate}\n' for i in range(120))
        await hass.async_add_executor_job(upload.file_path(file_id).write_text, csv)
        options = await manager.options.async_init(entry.entry_id)
        for data, step in [
            ({'next_step_id': 'export'}, 'export'),
            ({'name': f'Sales {rate}', 'start': effective, 'file': file_id}, 'preview'),
            ({'confirm': True}, None),
        ]:
            options = await manager.options.async_configure(options['flow_id'], data)
            assert options.get('step_id') == step, options
        await hass.async_block_till_done()
        assert entry.runtime_data.data['export_price'] == 0.1
    assert [v['name'] for v in entry.data['exports']] == ['Sales 0.1', 'Sales 0.3']
    assert entry.runtime_data.data['value'] == 0
    await hass.services.async_call(DOMAIN, 'recalculate', {
        'entry_id': entry.entry_id, 'start': start.date().isoformat(), 'confirm': True,
    }, blocking=True)
    assert await manager.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert abs(entry.runtime_data.data['value'] - hours / 10) < 1e-8
    assert entry.runtime_data.data['missing'] == 0
    results = await recorder.async_add_executor_job(statistics_during_period, hass, start,
        start + hours * HOUR, set(entry.runtime_data.ids.values()), 'hour', None, {'change'})
    for key, price in [('cost', 0.5), ('value', 0.1)]:
        records = results[entry.runtime_data.ids[key]]
        assert len(records) == hours and all(abs(r['change'] - price) < 1e-8 for r in records), records[:2]
    assert any(s.state == '0.25' and s.attributes.get('unit_of_measurement') == 'USD/kWh'
               for s in hass.states.async_all('sensor'))
    before = entry.runtime_data.state['ledger'].copy()
    previous = start - timedelta(days=32)
    async_import_statistics(hass, {
        'source': 'recorder', 'statistic_id': 'sensor.old_grid', 'unit_class': 'energy',
        'unit_of_measurement': 'kWh', 'name': None, 'has_sum': True,
        'mean_type': StatisticMeanType.NONE,
    }, [{'start': previous + (i - 1) * HOUR, 'state': i, 'sum': i} for i in range(769)])
    await recorder.async_block_till_done()
    for days, amount in [(1, 0.35), (32, 0.2)]:
        options = await manager.options.async_init(entry.entry_id)
        for payload in [
            {'next_step_id': 'prepend'},
            {'name': 'Earlier', 'start': (start - days * timedelta(days=1)).date().isoformat()},
            {'next_step_id': 'change'}, {'period': '0'},
            {'name': 'Early', 'delivery': 0.12, 'bundled': amount},
            {'next_step_id': 'save'},
        ]:
            options = await manager.options.async_configure(options['flow_id'], payload)
        await hass.async_block_till_done()
        assert options['type'] == 'create_entry', options
    for _ in range(2):
        await hass.services.async_call(DOMAIN, 'recalculate', {
            'entry_id': entry.entry_id, 'start': previous.date().isoformat(),
            'previous_imports': ['sensor.old_grid'], 'confirm': True, 'extend_export': True,
        }, blocking=True)
        await recorder.async_block_till_done()
        assert entry.runtime_data.state['ledger'] == before
        sid = entry.runtime_data.ids['cost']
        back = await recorder.async_add_executor_job(statistics_during_period, hass,
            previous - HOUR, start + HOUR, {sid}, 'hour', None, {'change', 'sum'})
        assert len(back[sid]) == 770 and back[sid][0]['sum'] == 0
        for i, row in enumerate(back[sid][1:]):
            expected = 0.2 if i < 744 else 0.35 if i < 767 else 0 if i == 767 else 0.5
            assert abs(row['change'] - expected) < 1e-7, (i, row)
    print('Verified two historical plans, meter precedence, repeat replay and protected opening balances')
    print(f'Verified native setup, upload, explicit replay, reload and {hours} hourly cost/credit pairs')


async def run(root):
    hass = HomeAssistant(root)
    loader.async_setup(hass)
    hass.config.skip_pip = True
    config = {'homeassistant': {'time_zone': 'UTC'}, 'recorder': {}, 'sensor': [],
              'http': {'server_host': ['127.0.0.1'], 'server_port': 18174}, 'file_upload': {}}
    assert await bootstrap.async_from_config_dict(config, hass)
    await hass.async_start()
    try:
        await exercise(hass, Path(root))
    finally:
        await hass.async_stop()


if __name__ == '__main__':
    with TemporaryDirectory() as root:
        component = Path('custom_components') / DOMAIN
        shutil.copytree(component, Path(root) / component)
        asyncio.run(run(root))
