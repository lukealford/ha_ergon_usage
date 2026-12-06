"""Read hourly usage from an Ergon NEM12 meter export."""

from __future__ import annotations

import csv
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import io
import re

from .models import UsageReading
from .normalize import BRISBANE

MAX_CSV_BYTES = 8 * 1024 * 1024
_TARIFFS = {"E1": "Tariff 11", "E2": "Tariff 33"}
_KWH_VALUE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,12})?")


class Nem12Error(ValueError):
    """An import error whose message does not expose any file contents."""


def parse_nem12(data: bytes, account_id: str) -> list[UsageReading]:
    """Validate one complete export and aggregate its intervals by Brisbane hour."""
    try:
        with io.StringIO(data.decode("utf-8-sig"), newline="") as source:
            return _read_nem12(csv.reader(source, strict=True), account_id)
    except (UnicodeError, csv.Error):
        raise Nem12Error("The upload is not a valid UTF-8 CSV file.") from None


def _read_nem12(rows, account_id: str) -> list[UsageReading]:
    records = (row for row in rows if any(row))
    header = next(records, [])
    if header[:2] == ["100", "NEM13"]:
        raise Nem12Error("NEM13 contains cumulative readings. Upload the NEM12 interval CSV.")
    if header[:2] != ["100", "NEM12"]:
        raise Nem12Error("Upload an Ergon NEM12 interval CSV.")

    meter_site = None
    stream: tuple[str, int] | None = None
    readings: list[UsageReading] = []
    seen: set[tuple[str, date]] = set()
    for row in records:
        record_type = row[0]
        if record_type == "200":
            if len(row) < 9 or not row[1].strip():
                raise Nem12Error("The CSV has an incomplete meter stream record.")
            if meter_site is not None and meter_site != row[1]:
                raise Nem12Error("The CSV must contain readings for only one site.")
            meter_site = row[1]
            if row[3] not in _TARIFFS or row[7].lower() != "kwh":
                raise Nem12Error("Only the E1 and E2 kWh streams are supported.")
            if row[8] not in {"5", "15", "30"}:
                raise Nem12Error("Only 5-, 15-, and 30-minute intervals are supported.")
            stream = (_TARIFFS[row[3]], int(row[8]))
        elif record_type == "300" and stream is not None:
            tariff, minutes = stream
            day, hourly = _hourly_values(row, minutes)
            if (tariff, day) in seen:
                raise Nem12Error("The CSV repeats a day for the same meter stream.")
            seen.add((tariff, day))
            midnight = datetime.combine(day, time.min, tzinfo=BRISBANE)
            readings.extend(
                UsageReading(account_id, tariff, midnight + timedelta(hours=hour), kwh)
                for hour, kwh in enumerate(hourly)
            )
        elif record_type == "400":
            if len(row) < 4 or row[3].startswith("N"):
                raise Nem12Error("The CSV contains missing or invalid interval readings.")
        elif record_type == "500":
            continue
        elif record_type == "900":
            if next(records, None) is not None:
                raise Nem12Error("The CSV contains records after the end marker.")
            if not readings:
                raise Nem12Error("The CSV contains no interval readings.")
            return readings
        else:
            raise Nem12Error("The CSV contains an unexpected interval data record.")

    raise Nem12Error("The CSV is incomplete. Upload the full NEM12 export.")


def _hourly_values(row: list[str], minutes: int) -> tuple[date, list[Decimal]]:
    end = 2 + 1440 // minutes
    if len(row) <= end or row[end].startswith("N"):
        raise Nem12Error("The CSV contains missing or invalid interval readings.")
    try:
        day = datetime.strptime(row[1], "%Y%m%d").date()
    except ValueError:
        raise Nem12Error("The CSV contains an invalid reading date.") from None
    fields = row[2:end]
    if any(_KWH_VALUE.fullmatch(field) is None for field in fields):
        raise Nem12Error("The CSV contains missing or invalid interval readings.")
    try:
        values = [Decimal(field) for field in fields]
    except InvalidOperation:
        raise Nem12Error("The CSV contains an invalid interval reading.") from None
    per_hour = 60 // minutes
    return day, [
        sum(values[start:start + per_hour], Decimal(0))
        for start in range(0, len(values), per_hour)
    ]
