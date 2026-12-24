"""Import hourly USD/kWh export credits into a dense UTC lookup table."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from math import isfinite
from pathlib import Path
import re
from struct import Struct
from typing import BinaryIO
from uuid import uuid4
from zipfile import BadZipFile, ZipFile, is_zipfile
from zlib import crc32, error as ZlibError

_MAX_BYTES = 64 * 1024 * 1024
_MAX_HOURS = 250_000  # PG&E publishes 20 years per vintage.
_MAX_LINE = 4096
_HEADER = Struct('<4sqII')  # format, first Unix hour, number of hours, payload CRC
_PAIR = Struct('<dd')


@dataclass(frozen=True, slots=True)
class ExportRates:
    """One pair of credits per hour, including both folds of local DST."""

    first_hour: int
    data: bytes

    def at(self, when: datetime) -> tuple[float, float] | None:
        """Return delivery and generation credits, or None outside coverage."""
        if when.utcoffset() is None:
            raise ValueError('Expected an aware datetime')
        offset = (int(when.timestamp() // 3600) - self.first_hour) * _PAIR.size
        if 0 <= offset < len(self.data):
            return _PAIR.unpack_from(self.data, offset)
        return None


def load(directory: Path, file: str) -> ExportRates:
    """Read a validated local rate table without accepting arbitrary paths."""
    if not re.fullmatch(r'[0-9a-f]{32}\.bin', file) or (directory / file).is_symlink():
        raise ValueError('Invalid export file name')
    with (directory / file).open('rb') as stream:
        header = stream.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise ValueError('Truncated export file')
        magic, first, count, checksum = _HEADER.unpack(header)
        if magic != b'ET01' or not 0 < count <= _MAX_HOURS:
            raise ValueError('Invalid export header')
        size = count * _PAIR.size
        data = stream.read(size + 1)
        if len(data) != size or crc32(data) != checksum:
            raise ValueError('Damaged export data')
    return ExportRates(first, data)


def _lines(stream: BinaryIO):
    # These schemas contain one physical line per record. Limit allocations even
    # for inputs with millions of commas or a missing newline.
    total = 0
    while line := stream.readline(_MAX_LINE + 1):
        total += len(line)
        if len(line) > _MAX_LINE or total > _MAX_BYTES:
            raise ValueError('Export CSV exceeds size limit')
        yield line.decode('utf-8')


def _price(value: str) -> float:
    price = float(value)
    if not isfinite(price):
        raise ValueError('Non-finite export credit')
    return price


def _utc_hour(value: str) -> int:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError('Expected an offset-aware timestamp')
    utc = stamp.astimezone(UTC)
    if utc.minute or utc.second or utc.microsecond:
        raise ValueError('Expected a UTC hour boundary')
    return int(utc.timestamp() // 3600)


@lru_cache(maxsize=8)
def _midnight(value: str) -> int:
    month, day, year = map(int, value.split('/'))
    return int(datetime(year, month, day, tzinfo=UTC).timestamp() // 3600)


def _parse(stream: BinaryIO, vintage: int, include_generation: bool) -> tuple[int, bytearray]:
    lines = _lines(stream)
    header = next(lines, '').removeprefix('\ufeff')
    fields = [field.strip().lower() for field in next(csv.reader([header], strict=True), [])]
    columns = set(fields)
    if not fields or len(fields) != len(columns):
        raise ValueError('Missing or duplicate export columns')
    pge = 'rin' in columns
    if pge:
        required = {'rin', 'datestart', 'timestart', 'dateend', 'timeend', 'value', 'unit'}
        if not required <= columns or not 2000 <= vintage <= 2099:
            raise ValueError('Invalid PG&E columns or vintage')
    elif columns - {'unit'} not in ({'timestamp', 'price'}, {'timestamp', 'delivery', 'generation'}):
        raise ValueError('Expected timestamp,price or timestamp,delivery,generation')

    delivery: dict[int, float] = {}
    generation: dict[int, float] = {}
    components = {
        f'USCA-PGXX-NB{vintage % 100:02d}-0000': delivery,
        f'USCA-XXPG-NB{vintage % 100:02d}-0000': generation,
    }
    split = pge or 'generation' in columns
    for number, line in enumerate(lines, 2):
        if not line.strip():
            continue
        try:
            row = dict(zip(fields, next(csv.reader([line], strict=True)), strict=True))
            if row.get('unit', 'USD/kWh').strip() not in ('USD/kWh', '$/kWh', 'Export $/kWh'):
                raise ValueError('Expected USD/kWh')
            if pge:
                target = components.get(row['rin'])
                if target is None:
                    continue
                hour, minute, second = map(int, row['timestart'].split(':'))
                if (
                    not 0 <= hour <= 23
                    or minute
                    or second
                    or row['datestart'] != row['dateend']
                    or row['timeend'].zfill(8) != f'{hour:02}:59:59'
                ):
                    raise ValueError('Expected a one-hour PG&E interval')
                # PG&E DateStart/TimeStart are UTC, not California wall time.
                key = _midnight(row['datestart']) + hour
                value = _price(row['value'])
            else:
                target = delivery
                key = _utc_hour(row['timestamp'])
                value = _price(row['delivery' if split else 'price'])
                if split:
                    generation[key] = _price(row['generation'])
            if key in target or len(target) >= _MAX_HOURS:
                raise ValueError('Duplicate hour or too many rates')
            target[key] = value
        except (ValueError, OverflowError, csv.Error) as err:
            raise ValueError(f'Invalid export row {number}: {err}') from err

    first = min(delivery, default=0)
    if not delivery or max(delivery) - first + 1 != len(delivery):
        raise ValueError('Missing delivery rates or gap in hourly coverage')
    if split and (include_generation or generation) and delivery.keys() != generation.keys():
        raise ValueError('Generation and delivery coverage differ')
    data = bytearray(len(delivery) * _PAIR.size)
    for key, value in delivery.items():
        credit = generation[key] if split and include_generation else 0.0
        _PAIR.pack_into(data, (key - first) * _PAIR.size, value, credit)
    return first, data


def prepare(source: Path, directory: Path, vintage: int, include_generation: bool) -> dict:
    """Validate an upload and persist only the selected hourly values."""
    if source.stat().st_size > _MAX_BYTES:
        raise ValueError('Export upload exceeds size limit')
    try:
        if is_zipfile(source):
            name = f'PG&E NBT EEC Values {vintage} Vintage.csv'
            with ZipFile(source) as archive:
                matches = [info for info in archive.infolist() if info.filename == name]
                if len(matches) != 1 or matches[0].file_size > _MAX_BYTES:
                    raise ValueError('Missing, ambiguous or oversized PG&E vintage')
                with archive.open(matches[0]) as member:
                    first, data = _parse(member, vintage, include_generation)
        else:
            with source.open('rb') as stream:
                first, data = _parse(stream, vintage, include_generation)
    except (BadZipFile, RuntimeError, EOFError, ZlibError, csv.Error) as err:
        raise ValueError('Invalid export archive or CSV') from err

    count = len(data) // _PAIR.size
    file = f'{uuid4().hex}.bin'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / file).open('xb') as output:
        output.write(_HEADER.pack(b'ET01', first, count, crc32(data)))
        output.write(data)
    return {
        'file': file,
        'first': datetime.fromtimestamp(first * 3600, UTC).isoformat(),
        'last': datetime.fromtimestamp((first + count - 1) * 3600, UTC).isoformat(),
        'hours': count,
    }
