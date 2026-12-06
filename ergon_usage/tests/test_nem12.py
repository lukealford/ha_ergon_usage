from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.nem12 import Nem12Error, parse_nem12


def test_maps_streams_and_combines_five_minute_values_into_brisbane_hours():
    rows = ["100,NEM12", "200,METER,,E1,E1,,,kWh,5"]
    rows.append(",".join(["300", "20261204", *(["0.125"] * 288), "A"]))
    rows.append("200,METER,,E2,E2,,,kWh,30")
    rows.append(",".join(["300", "20261204", *(["0.050"] * 48), "A"]))
    rows.append("900")
    readings = parse_nem12("\n".join(rows).encode(), "A-TEST")
    assert len(readings) == 48
    assert {r.tariff for r in readings} == {"Tariff 11", "Tariff 33"}
    assert readings[0].interval_start == datetime(2026, 12, 3, 14, tzinfo=timezone.utc)
    assert [r.kwh for r in readings[:24]] == [Decimal("1.500")] * 24
    assert [r.kwh for r in readings[24:]] == [Decimal("0.100")] * 24


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (b"100,NEM13\n250,data\n900", "NEM13"),
        (b"100,NEM12\n200,METER,,E1,E1,,,kWh,5\n300,20261204,1\n900", "interval"),
        (b"100,NEM12\n200,METER,,B1,B1,,,kWh,5\n900", "stream"),
        (b"100,NEM12\n200,METER,,E1,E1,,,kWh,5\n200,OTHER,,E2,E2,,,kWh,5\n900", "site"),
    ],
)
def test_rejects_unsupported_or_incomplete_files(source, message):
    with pytest.raises(Nem12Error, match=message):
        parse_nem12(source, "A-TEST")
