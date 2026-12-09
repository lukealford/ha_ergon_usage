"""Coordinator orchestration tests with fake clients and a real temporary ledger."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.coordinator import Coordinator
from app.errors import AuthenticationError, ExtractionError
from app.errors import ImportError as ErgonImportError
from app.ergon import FetchResult
from app.ledger import Ledger
from app.models import TariffRate, UsageReading
from app.normalize import BRISBANE, effective_usage_boundary

UTC = timezone.utc

ACCOUNT = "A-TEST123"
TARIFF = "Tariff 11"

# The default observed rate: 09:15 Brisbane two days ago.  Its effective
# usage boundary is 10:00 Brisbane that day, so earlier backfilled readings
# are deliberately unpriced (gap reporting).
RATE_OBSERVED_LOCAL = datetime(2026, 1, 1, 9, 15, tzinfo=BRISBANE)  # replaced per-test


class _Always:
    """Sentinel marking a failure that repeats on every attempt."""


_ALWAYS = _Always()


def _rate_observed(today: date) -> datetime:
    observed_local = datetime.combine(
        today - timedelta(days=2), time(9, 15), tzinfo=BRISBANE
    )
    return observed_local.astimezone(UTC)


class FakeErgon:
    """Records every call and serves deterministic hourly readings."""

    def __init__(self, history_days: int = 3) -> None:
        self.today = datetime.now(BRISBANE).date()
        self.rate = TariffRate(
            ACCOUNT,
            TARIFF,
            _rate_observed(self.today),
            Decimal("0.30"),
            Decimal("1.00"),
        )
        self.days = [self.today - timedelta(days=d) for d in range(history_days + 1)]
        self.calls: list = []
        self.requested_days: list[date] = []
        self.day_failures: dict[date, list] = {}
        self.corrected: dict[tuple[date, int], str] = {}
        self.extra_rate: TariffRate | None = None
        self.empty_days: set[date] = set()
        self.empty_days: set[date] = set()

    def readings_for(self, day: date) -> list[UsageReading]:
        readings = []
        for hour in range(24):
            local = datetime(day.year, day.month, day.day, hour, tzinfo=BRISBANE)
            kwh = self.corrected.get((day, hour), "0.1")
            readings.append(
                UsageReading(ACCOUNT, TARIFF, local.astimezone(UTC), Decimal(kwh))
            )
        return readings

    def correct(self, day: date, hour: int, kwh: str) -> None:
        self.corrected[(day, hour)] = kwh

    def change_rate(self, per_kwh: str) -> None:
        # Observed mid-window (yesterday 09:00 Brisbane) so its effective
        # boundary falls inside the existing usage and recalculation has
        # intervals to reprice.
        observed = datetime.combine(
            self.today - timedelta(days=1), time(9, 0), tzinfo=BRISBANE
        ).astimezone(UTC)
        self.extra_rate = TariffRate(
            ACCOUNT,
            TARIFF,
            observed,
            Decimal(per_kwh),
            Decimal("1.00"),
        )

    async def fetch_rates(self) -> tuple[TariffRate, ...]:
        self.calls.append("rates")
        rates = [self.rate]
        if self.extra_rate is not None:
            rates.append(self.extra_rate)
        return tuple(rates)

    async def fetch_rolling(self) -> FetchResult:
        self.calls.append("rolling")
        readings = [
            reading
            for day in self.days[-3:]
            if day not in self.empty_days
            for reading in self.readings_for(day)
        ]
        return FetchResult(ACCOUNT, tuple(readings), "structured")

    async def fetch_day(self, day: date) -> FetchResult:
        self.calls.append(("day", day))
        self.requested_days.append(day)
        failures = self.day_failures.get(day)
        if failures:
            failure = failures[0]
            if failure is _ALWAYS:
                raise ExtractionError()
            failures.pop(0)
            raise failure
        if day in self.empty_days:
            # Simulates Ergon data lag or a chart render failure: the page
            # renders but has no rows for the requested day.
            return FetchResult(ACCOUNT, (), "chart")
        return FetchResult(ACCOUNT, tuple(self.readings_for(day)), "structured")


@dataclass
class ImportCall:
    metadata: object
    points: tuple


class FakeHA:
    """Records import calls; ``fail_after`` fails the n-th import (1-based)."""

    def __init__(self) -> None:
        self.calls: list[ImportCall] = []
        self.fail_after: int | None = None
        self.sensors: dict[str, Decimal | None] = {}
        self.fail_sensor: str | None = None

    async def set_rate_sensor(self, entity_id, name, unit, value) -> None:
        if entity_id == self.fail_sensor:
            raise ErgonImportError("Could not update tariff sensor.")
        self.sensors[entity_id] = value

    async def import_statistics(self, metadata, points) -> None:
        if self.fail_after is not None and len(self.calls) + 1 == self.fail_after:
            raise ErgonImportError()
        self.calls.append(ImportCall(metadata, tuple(points)))


class FakeSettings:
    def __init__(self, **overrides) -> None:
        self.poll_interval_hours = 12
        self.initial_history_days = 3
        self.backfill_batch_days = 30
        self.request_delay_seconds = 1
        self.retry_limit = 2
        self.backfill_current_rate = False
        self.tou_tariffs = ("Tariff 11",)
        self.supply_start_date = None
        self.bill_day_of_month = 0
        for key, value in overrides.items():
            setattr(self, key, value)


@pytest.fixture
def ledger(tmp_path):
    opened = Ledger.open(tmp_path / "ledger.db")
    yield opened
    opened.close()


@pytest.fixture
def ergon():
    return FakeErgon()


@pytest.fixture
def ha():
    return FakeHA()


def make_coordinator(settings, ledger, ergon, ha) -> Coordinator:
    coordinator = Coordinator(
        settings,
        ergon,
        ledger,
        ha,
        sleep_func=_record_sleep,
        random_func=lambda: 0.5,
    )
    return coordinator


async def _record_sleep(seconds: float) -> None:  # pragma: no cover - replaced
    raise AssertionError("sleep hook not installed")


def make_recording_coordinator(settings, ledger, ergon, ha) -> tuple[Coordinator, list]:
    delays: list[float] = []

    async def sleep_func(seconds: float) -> None:
        delays.append(seconds)

    coordinator = Coordinator(
        settings,
        ergon,
        ledger,
        ha,
        sleep_func=sleep_func,
        random_func=lambda: 0.5,
    )
    return coordinator, delays


def backfill_start(ergon: FakeErgon, days: int) -> date:
    return ergon.today - timedelta(days=days)


def local_interval(day: date, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=BRISBANE).astimezone(UTC)


@pytest.mark.asyncio
async def test_tariff_sensors_publish_fresh_and_saved_rates(ledger, ergon, ha):
    ergon.extra_rate = TariffRate(
        ACCOUNT, "Tariff 33", ergon.rate.observed_at, Decimal("0.20"), None
    )
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    expected = {
        "sensor.ergon_a_test123_tariff_11_usage_rate": Decimal("0.30"),
        "sensor.ergon_a_test123_tariff_11_daily_supply_rate": Decimal("1.00"),
        "sensor.ergon_a_test123_tariff_33_usage_rate": Decimal("0.20"),
        "sensor.ergon_a_test123_tariff_33_daily_supply_rate": None,
    }
    assert ha.sensors == expected

    ergon.change_rate("0.32")
    ledger.set_runtime("rates_last_fetch_date", "")
    await coordinator.run_once("scheduled")
    expected["sensor.ergon_a_test123_tariff_11_usage_rate"] = Decimal("0.32")
    assert ha.sensors == expected

    ha.sensors.clear()
    ergon.calls.clear()
    ledger.set_runtime("portal_sync_paused", "Portal needs verification.")
    restarted, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await restarted.run_once("startup")
    assert ha.sensors == expected
    assert ergon.calls == []


@pytest.mark.asyncio
async def test_tariff_sensor_failure_allows_statistics_and_other_sensors(ledger, ergon, ha):
    ha.fail_sensor = "sensor.ergon_a_test123_tariff_11_usage_rate"
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    summary = await coordinator.run_once("startup")
    assert "import_error: Could not update tariff sensor." in summary.errors
    assert ha.sensors["sensor.ergon_a_test123_tariff_11_daily_supply_rate"] == Decimal("1.00")
    assert any(call.metadata.statistic_id == "ergon:a_test123_tariff_11" for call in ha.calls)


@pytest.mark.asyncio
async def test_csv_adds_missing_hours_and_publishes_while_portal_is_paused(ledger, ergon, ha):
    day = ergon.today - timedelta(days=1)
    original = UsageReading(ACCOUNT, TARIFF, local_interval(day, 0), Decimal("99"))
    ledger.upsert_readings([original])
    ledger.set_runtime("portal_sync_paused", "Portal paused for verification.")
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    source = "\n".join([
        "100,NEM12",
        "200,METER,,E1,E1,,,kWh,30",
        ",".join(["300", day.strftime("%Y%m%d"), *(["0.5"] * 48), "A"]),
        "900",
    ]).encode()

    assert coordinator.start_csv_import(source)
    assert not coordinator.start_csv_import(source)
    summary = await coordinator._run_task
    assert summary.readings_new == 23
    assert summary.readings_corrected == 0
    assert not summary.errors
    assert ledger.readings_from(ACCOUNT, TARIFF, None)[0] == original
    assert ha.calls
    assert ergon.calls == []
    assert coordinator.snapshot().phase == "paused"

    assert coordinator.start_csv_import(source)
    summary = await coordinator._run_task
    assert not summary.errors and summary.readings_new == 0


@pytest.mark.asyncio
async def test_regular_sync_before_csv_import_reuses_complete_rolling_days(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(
        FakeSettings(initial_history_days=365), ledger, ergon, ha
    )

    await coordinator.run_once("startup")

    assert ergon.calls == ["rates", "rolling"]
    assert coordinator.snapshot().history_imported is False
    assert coordinator.snapshot().backfill_total == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("csv_imported", [False, True])
async def test_sync_recovers_recent_gaps_even_with_old_checkpoints(ledger, ergon, ha, csv_imported):
    yesterday, missing, oldest = [ergon.today - timedelta(days=n) for n in (1, 2, 3)]
    if csv_imported:
        ledger.set_runtime("csv_history_account", ACCOUNT)
    ergon.empty_days.add(yesterday)
    ledger.complete_backfill(missing)

    async def empty_rolling():
        return FetchResult(ACCOUNT, (), "chart")

    ergon.fetch_rolling = empty_rolling
    coordinator, _ = make_recording_coordinator(
        FakeSettings(initial_history_days=1), ledger, ergon, ha
    )
    await coordinator.run_once("manual")

    assert ergon.requested_days == [yesterday, missing, oldest]
    assert not ledger.has_complete_day(ACCOUNT, (TARIFF,), local_interval(yesterday, 0))
    assert ledger.has_complete_day(ACCOUNT, (TARIFF,), local_interval(missing, 0))
    assert ledger.has_complete_day(ACCOUNT, (TARIFF,), local_interval(oldest, 0))

    ergon.empty_days.clear()
    await coordinator.run_once("scheduled")

    assert ergon.requested_days == [yesterday, missing, oldest, yesterday]
    assert ledger.has_complete_day(ACCOUNT, (TARIFF,), local_interval(yesterday, 0))


@pytest.mark.asyncio
async def test_resume_discards_an_old_automatic_backfill_queue(ledger, ergon, ha):
    old_day = ergon.today - timedelta(days=7)
    ledger.set_runtime("backfill_resume_days", old_day.isoformat())
    ledger.set_runtime("portal_sync_paused", "Portal paused for verification.")
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)

    assert coordinator.resume_sync() == (True, False)
    await coordinator._run_task

    assert ergon.calls == ["rates", "rolling"]
    assert not ledger.get_runtime("backfill_resume_days")


@pytest.mark.asyncio
async def test_automatic_backfill_reuses_csv_days_and_leaves_older_gaps(ledger, ergon, ha):
    settings = FakeSettings(initial_history_days=365)
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    yesterday = ergon.today - timedelta(days=1)
    recent_gap = yesterday - timedelta(days=1)
    last_recent_gap = yesterday - timedelta(days=2)
    older_gap = yesterday - timedelta(days=3)
    ledger.upsert_readings([ergon.readings_for(yesterday)[0]])
    source = "\n".join([
        "100,NEM12",
        "200,METER,,E1,E1,,,kWh,30",
        ",".join(["300", yesterday.strftime("%Y%m%d"), *(["0.5"] * 48), "A"]),
        "900",
    ]).encode()

    assert coordinator.start_csv_import(source)
    assert not (await coordinator._run_task).errors

    async def empty_rolling():
        ergon.calls.append("rolling")
        return FetchResult(ACCOUNT, (), "structured")

    ergon.fetch_rolling = empty_rolling
    restarted, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    await restarted.run_once("scheduled")
    assert restarted.snapshot().history_imported is True
    assert ergon.calls == ["rates", "rolling", ("day", recent_gap), ("day", last_recent_gap)]
    assert not ledger.has_complete_day(ACCOUNT, (TARIFF,), local_interval(older_gap, 0))


@pytest.mark.asyncio
async def test_backfill_fetches_partial_days_and_reuses_complete_days(ledger, ergon, ha):
    complete_day = ergon.today - timedelta(days=1)
    partial_day = ergon.today - timedelta(days=2)
    ledger.upsert_readings(ergon.readings_for(complete_day))
    ledger.upsert_readings(ergon.readings_for(ergon.today - timedelta(days=3)))
    ledger.upsert_readings(ergon.readings_for(partial_day)[:23])
    ledger.set_runtime("csv_history_account", ACCOUNT)
    # A separate account's reading for the missing hour does not complete this day.
    ledger.upsert_readings([
        UsageReading("A-OTHER", TARIFF, local_interval(partial_day, 23), Decimal("0")),
    ])

    async def empty_rolling():
        return FetchResult(ACCOUNT, (), "structured")

    ergon.fetch_rolling = empty_rolling
    coordinator, _ = make_recording_coordinator(
        FakeSettings(initial_history_days=2), ledger, ergon, ha
    )
    await coordinator.run_once("startup")

    assert ergon.requested_days == [partial_day]
    assert ledger.has_complete_day(ACCOUNT, (TARIFF,), local_interval(partial_day, 0))


@pytest.mark.asyncio
async def test_reset_backfill_forces_saved_day_after_restarting_coordinator(ledger, ergon, ha):
    day = ergon.today - timedelta(days=1)
    older_day = day - timedelta(days=1)
    ledger.upsert_readings(ergon.readings_for(day))
    ledger.complete_backfill(day)
    settings = FakeSettings(initial_history_days=1)
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    assert coordinator.reset_backfill(2) == 1

    restarted, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    await restarted.run_once("startup")
    await restarted.run_once("scheduled")

    assert ergon.requested_days == [day, older_day]
    assert ledger.pending_backfill(older_day, ergon.today) == []


@pytest.mark.asyncio
async def test_pending_backfill_day_logs_a_retry_without_completion(ledger, ergon, ha, caplog):
    # An empty backfill day must NOT be checkpointed: it stays pending so a
    # later batch retries it, until the empty-attempt limit is reached.
    settings = FakeSettings(initial_history_days=3, backfill_batch_days=30)
    empty_day = ergon.today - timedelta(days=3)
    ergon.empty_days = {empty_day}
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(3)
    with caplog.at_level("INFO", logger="app.coordinator"):
        await coordinator.run_once("startup")
    assert f"Backfill {empty_day}: no data" in caplog.text
    assert f"Backfill day {empty_day} complete" not in caplog.text
    start = backfill_start(ergon, 3)
    assert empty_day in ledger.pending_backfill(start, ergon.today)
    assert ledger.status().completed_backfill_days == 2

    # Data published later: the day backfills normally on a retry.
    ergon.empty_days.clear()
    await coordinator.run_once("scheduled")
    assert empty_day not in ledger.pending_backfill(start, ergon.today)


@pytest.mark.asyncio
async def test_empty_backfill_day_completes_after_attempt_limit(ledger, ergon, ha):
    settings = FakeSettings(initial_history_days=3, backfill_batch_days=30)
    empty_day = ergon.today - timedelta(days=3)
    ergon.empty_days = {empty_day}
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(3)
    for _ in range(5):
        await coordinator.run_once("scheduled")
    start = backfill_start(ergon, 3)
    # Genuinely empty day: stops being retried after the attempt limit.
    assert empty_day not in ledger.pending_backfill(start, ergon.today)
    assert ledger.status().completed_backfill_days == 3


@pytest.mark.asyncio
async def test_empty_backfill_day_stays_pending_and_retries(ledger, ergon, ha):
    # An empty backfill day must NOT be checkpointed: it stays pending so a
    # later batch retries it, until the empty-attempt limit is reached.
    settings = FakeSettings(initial_history_days=3, backfill_batch_days=30)
    empty_day = ergon.today - timedelta(days=3)
    ergon.empty_days = {empty_day}
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(3)
    await coordinator.run_once("startup")
    start = backfill_start(ergon, 3)
    assert empty_day in ledger.pending_backfill(start, ergon.today)
    assert ledger.status().completed_backfill_days == 2

    # Data published later: the day backfills normally on a retry.
    ergon.empty_days.clear()
    await coordinator.run_once("scheduled")
    assert empty_day not in ledger.pending_backfill(start, ergon.today)


@pytest.mark.asyncio
async def test_empty_backfill_day_completes_after_attempt_limit(ledger, ergon, ha):
    settings = FakeSettings(initial_history_days=3, backfill_batch_days=30)
    empty_day = ergon.today - timedelta(days=3)
    ergon.empty_days = {empty_day}
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(3)
    for _ in range(5):
        await coordinator.run_once("scheduled")
    start = backfill_start(ergon, 3)
    # Genuinely empty day: stops being retried after the attempt limit.
    assert empty_day not in ledger.pending_backfill(start, ergon.today)
    assert ledger.status().completed_backfill_days == 3


@pytest.mark.asyncio
async def test_republish_imports_all_without_portal_calls(ledger, ergon, ha):
    # Seed the ledger with a normal run, then wipe the HA import state.
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    calls_before = len(ergon.calls)
    ha.calls.clear()

    # Simulate a fresh process: account AND tariff list discovered by
    # fetches are gone.
    coordinator._tariffs = ()
    coordinator._account_id = None

    # Republish: full re-import purely from stored data.
    assert coordinator.republish() is True
    assert coordinator._run_task is not None
    await coordinator._run_task
    assert len(ergon.calls) == calls_before  # no portal activity
    assert ha.calls, "expected statistics re-imported"
    energy_calls = [c for c in ha.calls if c.metadata.unit_class == "energy"]
    assert energy_calls
    # The full history is re-imported (first point is the earliest reading).
    assert min(p.start for c in energy_calls for p in c.points) == local_interval(
        ergon.today - timedelta(days=3), 0
    )


@pytest.mark.asyncio
async def test_republish_creates_tou_statistics(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    ha.calls.clear()
    coordinator._tariffs = ()
    assert coordinator.republish() is True
    assert coordinator._run_task is not None
    await coordinator._run_task
    tou_names = {
        c.metadata.name
        for c in ha.calls
        if c.metadata.unit_class == "energy"
    }
    assert tou_names == {
        f"Ergon {TARIFF}",
        f"Ergon {TARIFF} offpeak",
        f"Ergon {TARIFF} daytime",
        f"Ergon {TARIFF} peak",
    }
    # The three windows' first points together cover all hours: the sums
    # of the last points across windows equal the single tariff's total.
    def last_sum(name: str) -> Decimal:
        calls = [c for c in ha.calls if c.metadata.name == name]
        return calls[-1].points[-1].sum

    assert (
        last_sum(f"Ergon {TARIFF} offpeak")
        + last_sum(f"Ergon {TARIFF} daytime")
        + last_sum(f"Ergon {TARIFF} peak")
        == last_sum(f"Ergon {TARIFF}")
    )


@pytest.mark.asyncio
async def test_backfill_runs_newest_first_batch_and_checkpoints(ledger, ergon, ha):
    settings = FakeSettings(initial_history_days=365)
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(365)
    summary = await coordinator.run_once("startup")
    # Explicit refreshes fetch even if the rolling window saved those days.
    assert ergon.requested_days == [
        ergon.today - timedelta(days=offset) for offset in range(1, 31)
    ]
    assert len(ledger.pending_backfill(backfill_start(ergon, 365), ergon.today)) == 335
    assert summary.backfill_days_processed == 30
    assert summary.backfill_days_failed == 0


@pytest.mark.asyncio
async def test_current_data_precedes_bounded_backfill(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("scheduled")
    assert ergon.calls[:2] == ["rates", "rolling"]
    assert ergon.calls[2:] == [
        ("day", day) for day in sorted(ergon.requested_days, reverse=True)
    ]


@pytest.mark.asyncio
async def test_corrected_overlap_reimports_from_earliest_change(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    corrected_day = ergon.today - timedelta(days=2)
    ergon.correct(corrected_day, 1, "2.5")
    await coordinator.run_once("scheduled")
    # The main tariff statistic is the one named exactly 'Ergon <tariff>'
    # (ToU window stats carry a window suffix).
    energy_calls = [
        c for c in ha.calls
        if c.metadata.unit_class == "energy"
        and c.metadata.name == f"Ergon {TARIFF}"
    ]
    assert energy_calls
    last = energy_calls[-1]
    assert last.points[0].start == local_interval(corrected_day, 1)
    # Cumulative across the full ledger after correction:
    # 2.4 (day-3) + 4.8 (corrected day-2) + 2.4 (day-1) = 9.6.
    assert last.points[-1].sum == Decimal("9.6")


@pytest.mark.asyncio
async def test_first_rate_does_not_create_costs_before_boundary(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    cost_calls = [c for c in ha.calls if c.metadata.unit_class is None]
    assert cost_calls
    assert all(
        call.metadata.name == f"Ergon {TARIFF} cost"
        or call.metadata.name.startswith(f"Ergon {TARIFF} ")
        and call.metadata.name.endswith(" cost")
        for call in cost_calls
    )
    energy_calls = [c for c in ha.calls if c.metadata.unit_class == "energy"]
    assert all(
        call.metadata.name == f"Ergon {TARIFF}"
        or call.metadata.name.startswith(f"Ergon {TARIFF} ")
        for call in energy_calls
    )
    boundary = effective_usage_boundary(_rate_observed(ergon.today))
    # The main tariff cost and ToU window costs must all respect the
    # non-retroactive boundary (ToU backfill_current_rate is off here).
    tariff_cost_only = [
        c for c in cost_calls if c.metadata.name == f"Ergon {TARIFF} cost"
    ]
    assert tariff_cost_only
    assert min(p.start for c in tariff_cost_only for p in c.points) >= boundary
    tou_cost_calls = [
        c
        for c in cost_calls
        if c.metadata.name != f"Ergon {TARIFF} cost"
    ]
    assert tou_cost_calls
    assert min(p.start for c in tou_cost_calls for p in c.points) >= boundary


@pytest.mark.asyncio
async def test_rate_change_recalculates_costs_from_new_boundary(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    ergon.change_rate("0.35")
    # Allow the next run to fetch rates again (new Brisbane day).
    ledger.set_runtime("rates_last_fetch_date", "2000-01-01")
    summary = await coordinator.run_once("scheduled")
    assert summary.rates_changed == 1
    assert ergon.extra_rate is not None
    new_boundary = effective_usage_boundary(ergon.extra_rate.observed_at)
    cost_calls = [c for c in ha.calls if c.metadata.unit_class is None]
    latest = cost_calls[-1]
    assert latest.points
    assert min(p.start for p in latest.points) >= new_boundary


@pytest.mark.asyncio
async def test_rates_fetched_once_per_day(ledger, ergon, ha):
    # Second run on the SAME Brisbane day must skip the portal rate fetch.
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    rates_calls = ergon.calls.count("rates")
    assert rates_calls == 1
    await coordinator.run_once("scheduled")
    assert ergon.calls.count("rates") == rates_calls


@pytest.mark.asyncio
async def test_restart_reuses_todays_rates_even_before_readings_are_stored(ledger, ergon, ha):
    ledger.record_rates((ergon.rate,))
    ledger.set_runtime("rates_last_fetch_date", ergon.today.isoformat())
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)

    await coordinator.run_once("startup")

    assert "rates" not in ergon.calls
    assert "rolling" in ergon.calls
    assert coordinator.snapshot().rates[TARIFF].per_kwh_aud == ergon.rate.per_kwh_aud


@pytest.mark.asyncio
async def test_failed_refresh_reuses_cached_rates_for_the_rest_of_the_day(ledger, ergon, ha):
    ledger.record_rates((ergon.rate,))
    ledger.set_runtime("rates_last_fetch_date", "2000-01-01")
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    original_fetch_rates = ergon.fetch_rates

    async def failing_fetch_rates():
        ergon.calls.append("rates")
        raise ExtractionError("No tariff cards found on the tariff page.")

    ergon.fetch_rates = failing_fetch_rates
    first = await coordinator.run_once("manual")
    assert first.errors
    assert ledger.get_runtime("rates_last_fetch_date") == "2000-01-01"
    assert coordinator.snapshot().rates[TARIFF].per_kwh_aud == ergon.rate.per_kwh_aud

    restarted, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await restarted.run_once("startup")
    assert ergon.calls.count("rates") == 1
    assert ergon.calls.count("rolling") == 2

    ergon.fetch_rates = original_fetch_rates
    restarted._now_func = lambda: datetime.now(UTC) + timedelta(days=1)
    await restarted.run_once("scheduled")
    assert ergon.calls.count("rates") == 2


@pytest.mark.asyncio
async def test_failed_rate_fetch_does_not_arm_the_gate(ledger, ergon, ha):
    # A failed authentication must leave rates due when the operator resumes.
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)

    original_fetch_rates = ergon.fetch_rates

    async def failing_fetch_rates():
        ergon.calls.append("rates")
        raise AuthenticationError()

    ergon.fetch_rates = failing_fetch_rates
    summary = await coordinator.run_once("startup")
    assert summary.errors
    assert ledger.get_runtime("rates_last_fetch_date") is None

    # Resume explicitly after the portal is reachable again.
    ergon.fetch_rates = original_fetch_rates
    await coordinator.run_once("scheduled")
    assert ergon.calls == ["rates"]
    assert coordinator.resume_sync() == (True, False)
    await coordinator._run_task
    assert ergon.calls.count("rates") == 2
    assert ledger.get_runtime("rates_last_fetch_date") is not None


@pytest.mark.asyncio
async def test_rates_refetched_on_a_new_day(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    # Simulate the day rolling over: clear the persisted fetch date.
    ledger.set_runtime("rates_last_fetch_date", "2000-01-01")
    await coordinator.run_once("scheduled")
    assert ergon.calls.count("rates") == 2


@pytest.mark.asyncio
async def test_supply_allocated_once_per_date_from_next_midnight(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    await coordinator.run_once("startup")
    cost_calls = [c for c in ha.calls if c.metadata.unit_class is None]
    latest = cost_calls[-1]
    midnights: dict[date, Decimal] = {}
    for point in latest.points:
        local = point.start.astimezone(BRISBANE)
        if (local.hour, local.minute) == (0, 0):
            midnights[local.date()] = point.state
    expected_dates = {ergon.today - timedelta(days=1), ergon.today}
    assert set(midnights) == expected_dates
    # Midnight supply lands on the midnight *ending* each complete date;
    # the newest usage day completes at tomorrow's midnight, which the
    # supply window does not include until that date's usage exists.
    # Supply is charged once per complete date: today-1 completes at
    # today's midnight, today completes at tomorrow's midnight.  The
    # midnight ending today-2 carries usage only (no supply yet).
    today_1 = midnights.pop(ergon.today - timedelta(days=1))
    today_0 = midnights.pop(ergon.today)
    assert today_1 == Decimal("1.030")  # 0.030 usage + 1.00 supply
    assert today_0 == Decimal("1.000")  # supply only, usage already counted


@pytest.mark.asyncio
async def test_delay_applied_before_each_backfill_day_fetch(ledger, ergon, ha):
    coordinator, delays = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    coordinator.reset_backfill(3)
    await coordinator.run_once("startup")
    # One delay before rolling + one before each of the 3 backfill day fetches.
    assert delays.count(1.0) == 4


@pytest.mark.asyncio
async def test_transient_retry_backs_off_then_completes(ledger, ergon, ha):
    settings = FakeSettings(retry_limit=2)
    coordinator, delays = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(3)
    failing_day = ergon.today - timedelta(days=3)
    ergon.day_failures[failing_day] = [ExtractionError()]
    summary = await coordinator.run_once("startup")
    assert 1.5 in delays  # min(300, 2**0) + uniform(0.5)
    assert summary.errors == ()
    assert summary.backfill_days_failed == 0
    assert ledger.pending_backfill(backfill_start(ergon, 3), ergon.today) == []


@pytest.mark.asyncio
async def test_retry_exhaustion_stops_batch_and_retains_days(ledger, ergon, ha):
    settings = FakeSettings(retry_limit=1)
    coordinator, delays = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(3)
    # Yesterday is the newest day in the requested refresh.
    failing_day = ergon.today - timedelta(days=1)
    ergon.day_failures[failing_day] = [_ALWAYS]
    summary = await coordinator.run_once("startup")
    assert summary.backfill_days_failed == 1
    assert summary.errors
    remaining = ledger.pending_backfill(backfill_start(ergon, 3), ergon.today)
    # The failing day stays pending; the batch stopped before the rest.
    assert remaining == [
        ergon.today - timedelta(days=3),
        ergon.today - timedelta(days=2),
        ergon.today - timedelta(days=1),
    ]
    assert [call for call in ergon.calls if call == ("day", failing_day)].count(
        ("day", failing_day)
    ) == 2  # initial attempt + one retry


@pytest.mark.asyncio
async def test_authentication_error_stops_without_retry(ledger, ergon, ha):
    coordinator, delays = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    coordinator.reset_backfill(3)
    failing_day = ergon.today - timedelta(days=1)
    ergon.day_failures[failing_day] = [AuthenticationError()]
    summary = await coordinator.run_once("startup")
    assert summary.backfill_days_failed == 1
    assert 1.5 not in delays  # no retry backoff happened
    assert failing_day in ledger.pending_backfill(backfill_start(ergon, 3), ergon.today)
    assert summary.errors
    assert ergon.requested_days == [failing_day]

    restarted, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    assert restarted.snapshot().phase == "paused"
    assert restarted.run_now("manual") == (False, False)
    await restarted.run_once("startup")
    await restarted.run_once("scheduled")
    await restarted.run_once("republish")
    assert restarted.snapshot().phase == "paused"
    assert ergon.requested_days == [failing_day]

    assert restarted.resume_sync() == (True, False)
    await restarted._run_task
    assert ergon.requested_days[1] == failing_day


@pytest.mark.asyncio
async def test_resume_starts_at_interrupted_day_without_restarting_earlier_work(ledger, ergon, ha):
    days = [ergon.today - timedelta(days=offset) for offset in range(1, 6)]
    complete, empty, interrupted, next_day, outside_batch = days
    settings = FakeSettings(initial_history_days=5, backfill_batch_days=4)
    coordinator, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    coordinator.reset_backfill(5)
    ergon.empty_days = {empty}
    ergon.day_failures[interrupted] = [AuthenticationError()]
    ergon.day_failures[next_day] = [AuthenticationError()]

    await coordinator.run_once("manual")
    assert ergon.calls == ["rates", "rolling", ("day", complete), ("day", empty), ("day", interrupted)]
    assert coordinator.snapshot().phase == "paused"

    restarted, _ = make_recording_coordinator(settings, ledger, ergon, ha)
    assert restarted.resume_sync() == (True, False)
    await restarted._run_task
    assert ergon.calls[5:] == [("day", interrupted), ("day", next_day)]
    assert restarted.snapshot().phase == "paused"

    assert restarted.resume_sync() == (True, False)
    await restarted._run_task
    assert ergon.calls[7:] == [("day", next_day)]
    assert ledger.pending_backfill(outside_batch, ergon.today) == [outside_batch, empty]

    await restarted.run_once("scheduled")
    assert ergon.calls[8:] == ["rolling", ("day", empty), ("day", outside_batch)]


@pytest.mark.asyncio
async def test_no_concurrent_runs_and_one_coalesced_followup(ledger, ergon, ha):
    coordinator, delays = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    stop = asyncio.Event()
    results: list[bool] = []
    requested = False

    async def sleep_func(seconds: float) -> None:
        nonlocal requested
        delays.append(seconds)
        if seconds == 1.0 and not requested:
            requested = True
            results.append(coordinator.request_run("during"))

    coordinator._sleep_func = sleep_func

    original_fetch_rates = ergon.fetch_rates

    async def counting_fetch_rates():
        result = await original_fetch_rates()
        if ergon.calls.count("rates") == 2:
            stop.set()
        return result

    ergon.fetch_rates = counting_fetch_rates
    # The rate-fetch gate would normally skip the second fetch on the same
    # day; force it due again so this test can observe two fetch cycles.
    original_run = coordinator._run

    async def run_with_gate_reset(reason):
        ledger.set_runtime("rates_last_fetch_date", "2000-01-01")
        return await original_run(reason)

    coordinator._run = run_with_gate_reset

    await asyncio.wait_for(coordinator.serve(stop), timeout=5)
    assert results == [False]
    assert ergon.calls.count("rates") == 2
    assert ergon.calls.count("rolling") == 2


@pytest.mark.asyncio
async def test_gap_reporting_surfaces_unpriced_intervals(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    summary = await coordinator.run_once("startup")
    assert summary.gaps
    assert any(TARIFF in gap for gap in summary.gaps)


@pytest.mark.asyncio
async def test_checkpoint_only_after_ha_acknowledgement(ledger, ergon, ha):
    coordinator, _ = make_recording_coordinator(FakeSettings(), ledger, ergon, ha)
    coordinator.reset_backfill(3)
    # Rolling publish imports: energy, ToU windows x2 (usage + cost each),
    # then tariff cost.  Fail the first backfill day's energy import —
    # the 9th import overall (energy + 3 ToU + 3 ToU costs + cost +
    # backfill energy).
    ha.fail_after = 9
    summary = await coordinator.run_once("startup")
    assert summary.errors
    assert summary.backfill_days_failed == 1
    assert coordinator.snapshot().backfill_completed == 0
    failing_day = ergon.today - timedelta(days=3)
    assert failing_day in ledger.pending_backfill(backfill_start(ergon, 3), ergon.today)
