"""Exercise hourly export uploads and local UTC rate lookups."""

from datetime import UTC, datetime
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

import pytest

from custom_components.energy_tariff.exports import load, prepare


PGE_HEADER = (
    'RIN,RateName,DateStart,TimeStart,DateEnd,TimeEnd,DayStart,DayEnd,'
    'ValueName,Value,Unit,RateType,Sector\n'
)
PGE_DELIVERY = (
    'USCA-PGXX-NB25-0000,NBT25,1/1/2025,8:00:00,1/1/2025,08:59:59,'
    '8,8,Jan Weekend HS0,0.00078,Export $/kWh,TOU,ALL\n'
)
PGE_GENERATION = (
    'USCA-XXPG-NB25-0000,NBT25,1/1/2025,8:00:00,1/1/2025,08:59:59,'
    '8,8,Jan Weekend HS0,0.08815,Export $/kWh,TOU,ALL\n'
)


def test_distinct_dst_hours_and_boundaries(tmp_path):
    source = tmp_path / 'rates.csv'
    source.write_text(
        '\ufefftimestamp,delivery,generation\r\n'
        '2025-11-02T01:00:00-08:00,0.03,-0.01\r\n'
        '2025-11-02T01:00:00-07:00,0.01,0.4\r\n'
    )
    directory = tmp_path / 'store'
    info = prepare(source, directory, 2025, True)
    assert info['hours'] == 2
    assert info['first'] == '2025-11-02T08:00:00+00:00'
    assert info['last'] == '2025-11-02T09:00:00+00:00'
    rates = load(directory, info['file'])
    local = datetime(2025, 11, 2, 1, 59, 59, tzinfo=ZoneInfo('America/Los_Angeles'))
    assert rates.at(local.replace(hour=0)) is None
    assert rates.at(local) == (0.01, 0.4)
    assert rates.at(local.replace(fold=1)) == (0.03, -0.01)
    assert rates.at(datetime(2025, 11, 2, 10, tzinfo=UTC)) is None
    with pytest.raises(ValueError):
        rates.at(local.replace(tzinfo=None))


def test_single_price_and_corrupt_storage(tmp_path):
    source = tmp_path / 'upload'
    source.write_text('timestamp,price\n2026-03-08T01:00-08:00,0\n2026-03-08T03:00-07:00,.15\n')
    file = prepare(source, tmp_path, 2025, True)['file']
    rates = load(tmp_path, file)
    assert rates.at(datetime(2026, 3, 8, 9, tzinfo=UTC)) == (0, 0)
    assert rates.at(datetime(2026, 3, 8, 10, tzinfo=UTC)) == (0.15, 0)
    with pytest.raises(ValueError):
        load(tmp_path, '../' + file)
    with pytest.raises(ValueError):
        load(tmp_path, str(tmp_path / file))
    stored = tmp_path / file
    stored.write_bytes(stored.read_bytes()[:-1] + b'\xff')
    with pytest.raises(ValueError):
        load(tmp_path, file)


@pytest.mark.parametrize('include', [True, False])
@pytest.mark.parametrize('archive', [True, False])
def test_pge_vintage(tmp_path, include, archive):
    source = tmp_path / 'upload'
    csv = PGE_HEADER + PGE_GENERATION + PGE_DELIVERY
    vintage = 2026 if archive else 2025
    if archive:
        with ZipFile(source, 'w', ZIP_DEFLATED) as out:
            out.writestr('PG&E NBT EEC Values 2025 Vintage.csv', 'unselected')
            out.writestr('PG&E NBT EEC Values 2026 Vintage.csv', csv.replace('NB25', 'NB26'))
            out.writestr('../escape', 'never extract')
    else:
        source.write_text(csv)
    directory = tmp_path / 'store'
    info = prepare(source, directory, vintage, include)
    assert info['first'] == info['last'] == '2025-01-01T08:00:00+00:00'
    rates = load(directory, info['file'])
    assert rates.at(datetime(2025, 1, 1, 8, tzinfo=UTC)) == (0.00078, 0.08815 if include else 0)
    assert not (tmp_path / 'escape').exists()
    with pytest.raises(ValueError):
        prepare(source, directory, 2027, include)


@pytest.mark.parametrize('csv', [
    'timestamp,price\n',
    'timestamp,price\n2025-01-01T00:00,1\n',
    'timestamp,price\n2025-01-01T00:10Z,1\n',
    'timestamp,price\n2025-01-01T00:00Z,nan\n',
    'timestamp,price\n2025-01-01T00:00Z,1\n2024-12-31T16:00-08:00,2\n',
    'timestamp,price\n2025-01-01T00:00Z,1\n2025-01-01T02:00Z,2\n',
    'timestamp,price,unit\n2025-01-01T00:00Z,1,USD/MWh\n',
    'timestamp,price\n2025-01-01T00:00Z,' + '1' * 5000,
    PGE_HEADER + PGE_DELIVERY,
    PGE_HEADER + PGE_DELIVERY * 2 + PGE_GENERATION,
    PGE_HEADER + PGE_DELIVERY + PGE_GENERATION.replace('1/1/', '1/2/'),
    PGE_HEADER + PGE_DELIVERY + PGE_GENERATION.replace('59:59', '29:59'),
    PGE_HEADER + PGE_DELIVERY + PGE_GENERATION.replace('$/kWh', 'c/kWh'),
])
def test_reject_invalid_upload(tmp_path, csv):
    source = tmp_path / 'upload'
    source.write_text(csv)
    directory = tmp_path / 'store'
    with pytest.raises(ValueError):
        prepare(source, directory, 2025, True)
    assert not directory.exists()
