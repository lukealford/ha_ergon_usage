"""Resumable coordination of Ergon synchronization, costing, and import.

The coordinator orchestrates one bounded run at a time: rates are recorded
before cost calculation, the rolling usage window is kept current, and a
bounded batch of the newest pending backfill days is completed only after
Home Assistant acknowledges the corresponding statistics imports.  Retry,
delay, and randomness are injected so tests never wait on real time.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
import random
from typing import Awaitable, Callable, Literal

from .config import Settings
from .costs import calculate_costs, cost_statistic_points
from .ergon import ROLLING_COMPLETED_DAYS, ErgonClient, FetchResult
from .errors import AuthenticationError, ErgonError
from .home_assistant import HomeAssistantClient, StatisticMetadata
from .ledger import EMPTY_DAY_ATTEMPT_LIMIT, Ledger
from .models import StatisticPoint, TariffRate
from .nem12 import Nem12Error, parse_nem12
from .normalize import BRISBANE, statistic_id
from .tou import (
    WINDOWS as TOU_WINDOWS,
    split_by_window,
    tou_cost_points,
    tou_statistic_id,
    tou_statistic_points,
    window_for,
)

logger = logging.getLogger(__name__)

Reason = Literal["startup", "scheduled", "manual", "republish", "csv_import"]

MAX_BACKOFF_SECONDS = 300
STARTUP_JITTER_MIN_SECONDS = 5
STARTUP_JITTER_MAX_SECONDS = 60
PORTAL_PAUSE_KEY = "portal_sync_paused"
BACKFILL_RESUME_DAYS = "backfill_resume_days"
CSV_HISTORY_ACCOUNT = "csv_history_account"
RATES_LAST_FETCH_DATE = "rates_last_fetch_date"
RATES_LAST_FAILED_REFRESH_DATE = "rates_last_failed_refresh_date"


@dataclass(frozen=True)
class RunSummary:
    """What one synchronization run observed, sanitized for logs."""

    reason: str
    rates_changed: int
    readings_new: int
    readings_corrected: int
    backfill_days_processed: int
    backfill_days_failed: int
    errors: tuple[str, ...] = field(default_factory=tuple)
    gaps: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RateView:
    """One rate as stored in the ledger, ready for serialization."""

    per_kwh_aud: Decimal
    daily_supply_aud: Decimal | None
    observed_at: datetime
    usage_effective_at: datetime
    supply_effective_at: datetime


@dataclass(frozen=True)
class CostView:
    """Accumulated cost components for one tariff."""

    usage_aud: Decimal
    supply_aud: Decimal


@dataclass(frozen=True)
class CoordinatorStatus:
    """Sanitized status view built from real ledger and run state."""

    phase: Literal["idle", "running", "error", "paused"]
    rates: dict[str, RateView]
    rate_periods: dict[str, list[RateView]]
    costs: dict[str, CostView]
    backfill_completed: int
    backfill_total: int
    imports: dict[str, datetime]
    last_run: RunSummary | None
    error: str | None
    gaps: tuple[str, ...]
    history_imported: bool = False


class Coordinator:
    """Owns the run cycle: rates, rolling usage, bounded backfill, imports."""

    def __init__(
        self,
        settings: Settings,
        ergon: ErgonClient,
        ledger: Ledger,
        home_assistant: HomeAssistantClient,
        *,
        sleep_func: Callable[[float], Awaitable[None]] | None = None,
        random_func: Callable[[], float] | None = None,
        now_func: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._ergon = ergon
        self._ledger = ledger
        self._home_assistant = home_assistant
        self._sleep_func = sleep_func or asyncio.sleep
        self._random_func = random_func or random.random
        self._now_func = now_func or (lambda: datetime.now(timezone.utc))
        self._run_lock = asyncio.Lock()
        self._pending = asyncio.Event()
        self._account_id: str | None = None
        self._tariffs: tuple[str, ...] = ()
        self._last_run: RunSummary | None = None
        self._last_error: str | None = None
        self._run_task: asyncio.Task[RunSummary] | None = None

    # -- public API -------------------------------------------------------

    def snapshot(self) -> CoordinatorStatus:
        """Return the sanitized status view (no credentials)."""

        status = self._ledger.status()
        paused_error = self._ledger.get_runtime(PORTAL_PAUSE_KEY)
        phase: Literal["idle", "running", "error", "paused"] = (
            "error" if self._last_error else "idle"
        )
        if self._run_active():
            phase = "running"
        elif paused_error:
            phase = "paused"
        rates: dict[str, RateView] = {}
        rate_periods: dict[str, list[RateView]] = {}
        costs: dict[str, CostView] = {}
        if self._account_id is not None:
            for tariff in self._tariffs:
                periods = self._ledger.rate_periods(self._account_id, tariff)
                if not periods:
                    continue
                current = periods[-1]
                rates[tariff] = RateView(
                    per_kwh_aud=current.per_kwh_aud,
                    daily_supply_aud=current.daily_supply_aud,
                    observed_at=self._last_observed(self._account_id, tariff),
                    usage_effective_at=current.usage_effective_at,
                    supply_effective_at=current.supply_effective_at,
                )
                rate_periods[tariff] = [
                    RateView(
                        per_kwh_aud=period.per_kwh_aud,
                        daily_supply_aud=period.daily_supply_aud,
                        observed_at=period.usage_effective_at,
                        usage_effective_at=period.usage_effective_at,
                        supply_effective_at=period.supply_effective_at,
                    )
                    for period in periods[:-1]
                ]
                components = self._ledger.cost_components_from(
                    self._account_id, tariff, None
                )
                costs[tariff] = CostView(
                    usage_aud=sum(
                        (component.usage_aud for component in components),
                        Decimal("0"),
                    ),
                    supply_aud=sum(
                        (component.supply_aud for component in components),
                        Decimal("0"),
                    ),
                )
        return CoordinatorStatus(
            phase=phase,
            rates=rates,
            rate_periods=rate_periods,
            costs=costs,
            backfill_completed=status.completed_backfill_days,
            backfill_total=status.completed_backfill_days + len(self._pending_backfill()),
            imports=dict(status.imports),
            last_run=self._last_run,
            error=paused_error or self._last_error,
            gaps=self._last_run.gaps if self._last_run else (),
            history_imported=self._has_imported_history(),
        )

    def _last_observed(self, account_id: str, tariff: str) -> datetime:
        periods = self._ledger.rate_periods(account_id, tariff)
        return max(period.usage_effective_at for period in periods)

    def _has_imported_history(self) -> bool:
        imported_account = self._ledger.get_runtime(CSV_HISTORY_ACCOUNT)
        return imported_account is not None and imported_account == (
            self._account_id or self._ledger.any_account_id()
        )

    def _pending_backfill(self) -> list[date]:
        today = self._today_brisbane()
        pending = set(self._ledger.pending_backfill(today, today, include_older_refreshes=True))
        if self._account_id is not None:
            for offset in range(1, ROLLING_COMPLETED_DAYS + 1):
                day = today - timedelta(days=offset)
                start = datetime.combine(day, time.min, tzinfo=BRISBANE)
                if not self._ledger.has_complete_day(self._account_id, self._tariffs, start):
                    pending.add(day)
        return sorted(pending)

    def request_run(self, reason: str) -> bool:
        """Request a run; return False when a run is active (coalesced)."""

        if self._ledger.get_runtime(PORTAL_PAUSE_KEY):
            return False
        if self._run_active():
            self._pending.set()
            return False
        return True

    def run_now(self, reason: Reason) -> tuple[bool, bool]:
        """Trigger a manual run from the web layer.

        Returns ``(accepted, coalesced)``.  When idle, schedules the run as a
        task and returns ``(True, False)``; when a run is active, records the
        pending request and returns ``(True, True)`` so nothing is lost.
        """

        if reason not in {"republish", "csv_import"} and self._ledger.get_runtime(PORTAL_PAUSE_KEY):
            return (False, False)
        if self._run_active():
            self._pending.set()
            return (True, True)
        self._run_task = asyncio.get_running_loop().create_task(
            self.run_once(reason)
        )
        return (True, False)

    def resume_sync(self) -> tuple[bool, bool]:
        """Explicitly clear the portal pause and continue synchronization."""
        if self._run_active() or not self._ledger.get_runtime(PORTAL_PAUSE_KEY):
            return (False, False)
        self._ledger.set_runtime(PORTAL_PAUSE_KEY, "")
        return self.run_now("manual")

    def start_csv_import(self, data: bytes) -> bool:
        """Queue a local import without touching the Ergon portal."""
        if self._run_active():
            return False
        self._run_task = asyncio.get_running_loop().create_task(
            self.run_once("csv_import", csv_data=data)
        )
        return True

    def _run_active(self) -> bool:
        return self._run_lock.locked() or (
            self._run_task is not None and not self._run_task.done()
        )

    async def run_once(self, reason: Reason, *, csv_data: bytes | None = None) -> RunSummary:
        """Perform one full synchronization cycle, serialized."""

        logger.info("Sync run starting (reason: %s).", reason)
        async with self._run_lock:
            paused_error = self._ledger.get_runtime(PORTAL_PAUSE_KEY)
            if reason not in {"republish", "csv_import"} and paused_error:
                errors = [paused_error]
                await self._publish_rates(errors)
                summary = RunSummary(reason, 0, 0, 0, 0, 0, errors=tuple(errors))
            elif reason == "csv_import":
                summary = await self._import_csv(csv_data or b"")
            else:
                summary = await self._run(reason)
            self._last_run = summary
            if summary.errors:
                self._last_error = summary.errors[-1]
            else:
                self._last_error = None
            logger.info(
                "Sync run finished: %d new, %d corrected readings; "
                "%d rate changes; backfill %d processed, %d failed; "
                "gaps: %d; errors: %d.",
                summary.readings_new,
                summary.readings_corrected,
                summary.rates_changed,
                summary.backfill_days_processed,
                summary.backfill_days_failed,
                len(summary.gaps),
                len(summary.errors),
            )
            if summary.errors:
                for error in summary.errors:
                    logger.warning("Sync error: %s", error)
            return summary

    async def _import_csv(self, data: bytes) -> RunSummary:
        self._restore_backfill_scope()
        errors: list[str] = []
        imported = 0
        if self._account_id is None:
            errors.append("A single Ergon account must be known before importing a CSV.")
        else:
            try:
                readings = await asyncio.to_thread(parse_nem12, data, self._account_id)
            except Nem12Error as error:
                errors.append(str(error))
            else:
                await self._publish_rates(errors)
                result = self._ledger.upsert_readings(readings, preserve_existing=True)
                imported = result.new
                saved_tariffs = self._ledger.distinct_tariffs(self._account_id)
                self._tariffs = tuple(dict.fromkeys((*self._tariffs, *saved_tariffs)))
                try:
                    # Replaying the same file can recover a previously failed HA import.
                    await self._publish(errors, min(reading.interval_start for reading in readings))
                except ErgonError:
                    pass  # _publish records the Home Assistant failure.
                else:
                    self._ledger.set_runtime(CSV_HISTORY_ACCOUNT, self._account_id)
                logger.info("NEM12 CSV: %d added, %d already saved.", imported, result.unchanged)
        return RunSummary("csv_import", 0, imported, 0, 0, 0, errors=tuple(errors))

    async def serve(self, stop: asyncio.Event) -> None:
        """Jittered startup run, then poll until stopped, honoring coalescing."""

        jitter = STARTUP_JITTER_MIN_SECONDS + self._random_func() * (
            STARTUP_JITTER_MAX_SECONDS - STARTUP_JITTER_MIN_SECONDS
        )
        await self._sleep(jitter)
        await self.run_once("startup")
        while not stop.is_set():
            if self._pending.is_set():
                self._pending.clear()
                await self.run_once("manual")
                continue
            try:
                await self._wait_for(stop, self._settings.poll_interval_hours * 3600)
            except TimeoutError:
                pass
            if stop.is_set():
                return
            await self.run_once("scheduled")

    # -- internals --------------------------------------------------------

    async def _wait_for(self, stop: asyncio.Event, timeout: float) -> None:
        """Wait until ``stop`` is set or ``timeout`` elapses."""

        await asyncio.wait_for(stop.wait(), timeout=timeout)

    async def _sleep(self, seconds: float) -> None:
        await self._sleep_func(seconds)

    async def _inter_request_delay(self) -> None:
        if self._settings.request_delay_seconds > 0:
            await self._sleep(float(self._settings.request_delay_seconds))

    async def _run(self, reason: Reason) -> RunSummary:
        errors: list[str] = []
        rate_boundary: datetime | None = None

        if reason == "republish":
            # No portal access at all: recompute from the ledger (which
            # already holds every fetched reading and rate) and re-import
            # the complete history to Home Assistant.
            # Both account and tariff list are only populated by portal
            # fetches; a fresh process has neither, so recover both from
            # the ledger instead of silently importing nothing.
            if self._account_id is None:
                self._account_id = self._ledger.any_account_id()
            if not self._tariffs and self._account_id is not None:
                self._tariffs = self._ledger.distinct_tariffs(self._account_id)
            if self._account_id is not None and not self._tariffs:
                logger.info(
                    "Republish: account %s, tariffs from ledger: %s.",
                    self._account_id,
                    ", ".join(self._tariffs),
                )
            await self._publish_rates(errors)
            await self._publish(errors, None)
            return RunSummary(
                reason=reason,
                rates_changed=0,
                readings_new=0,
                readings_corrected=0,
                backfill_days_processed=0,
                backfill_days_failed=0,
                errors=tuple(errors),
                gaps=self._report_gaps(),
            )

        saved_batch = self._ledger.get_runtime(BACKFILL_RESUME_DAYS)
        if saved_batch:
            self._restore_backfill_scope()
            pending = set(self._pending_backfill())
            days = [date.fromisoformat(value) for value in saved_batch.split()]
            remaining = [day for day in days if day in pending]
            if remaining:
                await self._publish_rates(errors)
                processed, failed = await self._backfill_batch(errors, resume_days=remaining)
                return RunSummary(
                    reason=reason,
                    rates_changed=0,
                    readings_new=0,
                    readings_corrected=0,
                    backfill_days_processed=processed,
                    backfill_days_failed=failed,
                    errors=tuple(errors),
                    gaps=self._report_gaps(),
                )
            self._ledger.set_runtime(BACKFILL_RESUME_DAYS, "")

        rates = await self._fetch_rates_if_due(errors)
        rate_result = None
        if rates:
            rate_result = self._ledger.record_rates(rates)
            self._ledger.set_runtime(RATES_LAST_FETCH_DATE, self._today_brisbane().isoformat())
            if rate_result.changed:
                rate_boundary = rate_result.earliest_affected_boundary
        await self._publish_rates(errors)

        # Billing-period rollover (bill_day_of_month): reconcile supply
        # costs once per period so HA tracks the CURRENT bill.
        if self._account_id is not None:
            await self._maybe_rollover_supply_period()

        # After a full cost reset, the first run that successfully fetched
        # fresh rates must republish the ENTIRE history to HA (the earlier
        # reset-time republish ran before rates existed and could not
        # rebuild costs).
        if self._ledger.get_runtime("full_republish_pending") == "1" and rates:
            logger.info(
                "Cost reset recovery: republishing full history now that "
                "rates are available."
            )
            self._ledger.set_runtime("full_republish_pending", "0")
            await self._publish(errors, None)

        upsert = None
        processed = failed = 0
        if not self._ledger.get_runtime(PORTAL_PAUSE_KEY):
            upsert = await self._sync_rolling(errors, rate_boundary)
        if not self._ledger.get_runtime(PORTAL_PAUSE_KEY):
            processed, failed = await self._backfill_batch(errors)

        return RunSummary(
            reason=reason,
            rates_changed=rate_result.changed if rate_result else 0,
            readings_new=upsert.new if upsert else 0,
            readings_corrected=upsert.corrected if upsert else 0,
            backfill_days_processed=processed,
            backfill_days_failed=failed,
            errors=tuple(errors),
            gaps=self._report_gaps(),
        )

    async def _fetch_rates_if_due(
        self, errors: list[str]
    ) -> tuple[TariffRate, ...]:
        """Refresh saved rates once per Brisbane day."""
        account_id = self._account_id or self._ledger.any_account_id()
        saved_rates = self._ledger.rate_scope(account_id)
        if saved_rates is not None:
            self._account_id, saved_tariffs = saved_rates
            if not self._tariffs:
                self._tariffs = saved_tariffs
            today = self._today_brisbane().isoformat()
            if self._ledger.get_runtime(RATES_LAST_FETCH_DATE) == today:
                logger.info("Rates already fetched today; using saved rates.")
                return ()
            if self._ledger.get_runtime(RATES_LAST_FAILED_REFRESH_DATE) == today:
                logger.info("Today's rate refresh failed; using saved rates until tomorrow.")
                return ()
        rates = await self._fetch_rates(errors)
        if (
            not rates
            and saved_rates is not None
            and not self._ledger.get_runtime(PORTAL_PAUSE_KEY)
        ):
            self._ledger.set_runtime(
                RATES_LAST_FAILED_REFRESH_DATE, self._today_brisbane().isoformat()
            )
        return rates

    async def _fetch_rates(self, errors: list[str]) -> tuple[TariffRate, ...]:
        logger.info("Fetching tariff rates from the portal...")
        try:
            rates = await self._ergon.fetch_rates()
        except ErgonError as error:
            self._record_portal_error(error, errors)
            logger.warning("Rate fetch failed: %s", self._sanitize(error))
            return ()
        if rates:
            self._account_id = rates[0].account_id
            seen: dict[str, None] = {}
            for rate in rates:
                seen.setdefault(rate.tariff, None)
            self._tariffs = tuple(seen)
            logger.info(
                "Rates fetched for account %s: %s.",
                self._account_id,
                ", ".join(
                    f"{r.tariff} {r.per_kwh_aud}/kWh"
                    for r in rates
                ),
            )
        return rates

    async def _sync_rolling(
        self, errors: list[str], rate_boundary: datetime | None
    ) -> object | None:
        await self._inter_request_delay()
        try:
            result = await self._ergon.fetch_rolling()
        except ErgonError as error:
            self._record_portal_error(error, errors)
            logger.warning("Rolling sync failed: %s", self._sanitize(error))
            return None
        self._note_scope(result)
        upsert = self._ledger.upsert_readings(result.readings)
        logger.info(
            "Rolling sync (%s): %d readings (%d new, %d corrected, %d unchanged).",
            result.source,
            len(result.readings),
            upsert.new,
            upsert.corrected,
            upsert.unchanged,
        )
        earliest = _earliest(upsert.earliest_changed, rate_boundary)
        await self._publish(errors, earliest)
        return upsert

    def reset_backfill(self, days: int) -> int:
        """Request fresh backfill readings for the last ``days`` days."""

        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            raise ValueError("days must be a positive integer.")
        today = self._today_brisbane()
        start = today - timedelta(days=days)
        cleared = self._ledger.reset_backfill(start, today)
        logger.info(
            "Backfill reset: cleared %d day markers (%s .. %s).",
            cleared,
            start.isoformat(),
            today.isoformat(),
        )
        return cleared

    def republish(self) -> bool:
        """Re-import ALL stored statistics to Home Assistant, no scraping.

        Recomputes energy and cost points from the ledger (which already
        holds every fetched reading and rate) and imports the complete
        history.  Use after fixing Energy Dashboard config or when HA's
        statistics look wrong.  Returns True when a run was started.
        """

        return self.run_now("republish")[0]

    async def reset_cost_data(self, day: date | None = None) -> bool:
        """Wipe rate periods and cost components, then re-publish.

        Without ``day``: deletes ALL rate periods and costs, CLEARS the
        cost statistics in HA (orphaned rows from corrupt imports survive
        plain re-imports), and schedules a full rebuild.  With ``day``:
        deletes only that Brisbane day's cost components and re-publishes
        from that day.  Returns True when a run was started.
        """

        if day is None:
            cleared = self._ledger.reset_cost_data()
            logger.info("Cost data reset: removed %d rate rows.", cleared)
            # Force the next run to fetch fresh rates (one clean period),
            # and republish the FULL history once they exist.
            self._ledger.set_runtime(RATES_LAST_FETCH_DATE, "")
            self._ledger.set_runtime(RATES_LAST_FAILED_REFRESH_DATE, "")
            self._ledger.set_runtime("full_republish_pending", "1")
            # HA keeps orphaned statistic rows from earlier corrupt imports
            # (timestamps the clean ledger no longer produces).  Delete the
            # cost statistics entirely; the next republish recreates them.
            if self._account_id is None:
                self._account_id = self._ledger.any_account_id()
            if self._account_id is not None:
                if not self._tariffs:
                    self._tariffs = self._ledger.distinct_tariffs(self._account_id)
                cost_ids = [
                    statistic_id(self._account_id, tariff) + "_cost"
                    for tariff in self._tariffs
                ]
                cost_ids += [
                    tou_statistic_id(self._account_id, t, w) + "_cost"
                    for t in self._settings.tou_tariffs
                    for w in TOU_WINDOWS
                ]
                try:
                    await self._home_assistant.clear_statistics(cost_ids)
                    logger.info(
                        "Cleared %d cost statistics in HA: %s",
                        len(cost_ids),
                        ", ".join(cost_ids),
                    )
                except ErgonError as error:
                    errors = [self._sanitize(error)]
                    logger.warning("Clearing statistics failed: %s", errors[0])
        else:
            if isinstance(day, bool) or not isinstance(day, date):
                raise ValueError("day must be a date.")
            start = datetime.combine(day, time.min, tzinfo=BRISBANE).astimezone(
                timezone.utc
            )
            end = start + timedelta(days=1)
            self._ledger.reset_cost_data(start, end)
            logger.info(
                "Cost data reset for %s (cost components only).", day.isoformat()
            )
        accepted, _ = self.run_now("republish")
        return accepted

    def _current_supply_period_start(self) -> date:
        """Start date of the current billing period (Brisbane local).

        With ``bill_day_of_month`` set, the period starts on that day of
        the month (clamped to the month's length for short months).  With
        only ``supply_start_date`` set, that fixed date is used verbatim.
        With neither, supply simply starts at first observation.
        """

        import calendar

        bill_day = self._settings.bill_day_of_month
        if not bill_day:
            if self._settings.supply_start_date is not None:
                return self._settings.supply_start_date
            raise ValueError("No billing period configuration.")
        today = self._today_brisbane()
        if today.day >= bill_day:
            return today.replace(day=bill_day)
        # Earlier in the month: period started last month.
        previous = today.replace(day=1) - timedelta(days=1)
        day = min(bill_day, calendar.monthrange(previous.year, previous.month)[1])
        return previous.replace(day=day)

    async def _maybe_rollover_supply_period(self) -> None:
        """Reconcile supply when the billing period rolls over.

        With ``bill_day_of_month`` configured: when the computed period
        start differs from the last reconciled one, delete cost
        components from the new period start onward and re-publish, so
        HA's running total always reflects the CURRENT bill period — no
        manual monthly date updates.
        """

        if self._settings.bill_day_of_month:
            return
        try:
            period_start = self._current_supply_period_start()
        except ValueError:
            return
        last = self._ledger.last_supply_period_start()
        if last == period_start.isoformat():
            return
        logger.info(
            "Billing period rolled over to %s; reconciling supply costs.",
            period_start.isoformat(),
        )
        self._ledger.set_supply_period_start(period_start.isoformat())
        start = datetime.combine(
            period_start, time.min, tzinfo=BRISBANE
        ).astimezone(timezone.utc)
        self._ledger.reset_cost_data(start, start + timedelta(days=400))
        accepted, _ = self.run_now("republish")
        if accepted:
            logger.info("Billing period reconciliation run scheduled.")

    def _effective_supply_start_date(self) -> date | None:
        """Supply catch-up start date honoring bill-day auto mode.

        With ``bill_day_of_month`` set, the catch-up date is the current
        billing period's start (recomputed each run).  Otherwise the
        fixed ``supply_start_date`` applies.
        """

        if self._settings.bill_day_of_month:
            return self._current_supply_period_start()
        return self._settings.supply_start_date

    async def _backfill_batch(
        self, errors: list[str], *, resume_days: list[date] | None = None
    ) -> tuple[int, int]:
        if resume_days:
            batch = resume_days
            logger.info("Resuming interrupted backfill at %s.", batch[0].isoformat())
        else:
            pending_days = self._pending_backfill()
            batch = sorted(pending_days, reverse=True)[: self._settings.backfill_batch_days]
            if batch:
                logger.info(
                    "Backfill: %d days pending, processing newest %d (%s .. %s).",
                    len(pending_days),
                    len(batch),
                    batch[0].isoformat(),
                    batch[-1].isoformat(),
                )
            else:
                logger.info("Backfill: no pending days.")
        for index, day in enumerate(batch):
            try:
                if await self._process_backfill_day(day, errors):
                    continue
            except AuthenticationError as error:
                remaining = " ".join(value.isoformat() for value in batch[index:])
                self._record_portal_error(error, errors, backfill_remaining=remaining)
            else:
                if resume_days:
                    remaining = " ".join(value.isoformat() for value in batch[index:])
                    self._ledger.set_runtime(BACKFILL_RESUME_DAYS, remaining)
            logger.warning(
                "Backfill day %s failed; stopping the remaining batch.",
                day.isoformat(),
            )
            return index, 1
        if resume_days:
            self._ledger.set_runtime(BACKFILL_RESUME_DAYS, "")
        return len(batch), 0

    async def _process_backfill_day(self, day: date, errors: list[str]) -> bool:
        refresh_token = self._ledger.backfill_refresh_token(day)
        day_start = datetime.combine(day, time.min, tzinfo=BRISBANE)
        if (
            refresh_token is None
            and self._account_id is not None
            and self._ledger.has_complete_day(self._account_id, self._tariffs, day_start)
        ):
            logger.info("Backfill %s: using complete saved readings.", day.isoformat())
            return await self._publish_backfill_day(day, errors, day_start, refresh_token)

        # Rates and the rolling window already loaded pages; every Ergon page
        # load is preceded by the configured inter-request delay.
        await self._inter_request_delay()
        logger.info("Backfill: fetching %s...", day.isoformat())
        result = await self._fetch_day(day, errors)
        if result is None:
            return False
        self._note_scope(result)
        upsert = self._ledger.upsert_readings(result.readings)
        logger.info(
            "Backfill %s: %d readings (%d new, %d corrected).",
            day.isoformat(),
            len(result.readings),
            upsert.new,
            upsert.corrected,
        )
        if not result.readings:
            if refresh_token is None:
                logger.info("Backfill %s: no data; will retry while in the recent window.", day)
                return True
            # Explicit refreshes can span older dates, so cap their empty retries.
            attempts = self._ledger.record_empty_backfill(day, refresh_token=refresh_token)
            if attempts is None:
                return True
            if attempts >= EMPTY_DAY_ATTEMPT_LIMIT:
                logger.warning(
                    "Backfill %s: empty after %d attempts; marking complete.",
                    day.isoformat(),
                    attempts,
                )
            else:
                logger.info(
                    "Backfill %s: no data (attempt %d/%d); will retry later.",
                    day.isoformat(),
                    attempts,
                    EMPTY_DAY_ATTEMPT_LIMIT,
                )
            return True
        return await self._publish_backfill_day(
            day, errors, upsert.earliest_changed, refresh_token
        )

    async def _publish_backfill_day(
        self, day: date, errors: list[str], earliest: datetime | None, refresh_token: str | None
    ) -> bool:
        try:
            await self._publish(errors, earliest)
        except ErgonError:
            # Errors are already recorded by _import; the day's checkpoint is
            # written only after Home Assistant acknowledges every import.
            return False
        if self._ledger.complete_backfill(day, refresh_token=refresh_token):
            logger.info("Backfill day %s complete.", day.isoformat())
        return True

    async def _fetch_day(self, day: date, errors: list[str]) -> FetchResult | None:
        attempt = 0
        while True:
            try:
                return await self._ergon.fetch_day(day)
            except AuthenticationError:
                raise
            except ErgonError as error:
                if not error.retryable or attempt >= self._settings.retry_limit:
                    errors.append(self._sanitize(error))
                    return None
                await self._sleep(min(MAX_BACKOFF_SECONDS, 2**attempt) + self._random_func())
                attempt += 1

    async def _publish_rates(self, errors: list[str]) -> None:
        account_id = self._account_id or self._ledger.any_account_id()
        scope = self._ledger.rate_scope(account_id)
        if scope is None:
            return
        account_id, tariffs = scope
        for tariff in tariffs:
            periods = self._ledger.rate_periods(account_id, tariff)
            if not periods:
                continue
            rate = periods[-1]
            slug = statistic_id(account_id, tariff).split(":", 1)[1]
            sensors = (
                ("usage_rate", "usage rate", "AUD/kWh", rate.per_kwh_aud),
                ("daily_supply_rate", "daily supply rate", "AUD/day", rate.daily_supply_aud),
            )
            for suffix, label, unit, value in sensors:
                try:
                    await self._home_assistant.set_rate_sensor(
                        f"sensor.ergon_{slug}_{suffix}", f"Ergon {tariff} {label}", unit, value
                    )
                except ErgonError as error:
                    errors.append(self._sanitize(error))

    async def _publish(self, errors: list[str], earliest: datetime | None) -> None:
        """Recalculate and import energy and cost statistics from ``earliest``."""

        if self._account_id is None:
            return
        logger.info(
            "Publishing statistics to Home Assistant (from %s)...",
            earliest.isoformat() if earliest else "beginning",
        )
        for tariff in self._tariffs:
            energy_points = self._ledger.points_from(self._account_id, tariff, earliest)
            if energy_points:
                await self._import(
                    errors,
                    StatisticMetadata(
                        statistic_id=statistic_id(self._account_id, tariff),
                        name=f"Ergon {tariff}",
                        unit_class="energy",
                        unit_of_measurement="kWh",
                    ),
                    energy_points,
                )
            await self._publish_tou(errors, tariff, earliest)
            await self._publish_costs(errors, tariff, earliest)

    async def _publish_tou(
        self, errors: list[str], tariff: str, earliest: datetime | None
    ) -> None:
        """Publish per-window Tariff 11 statistics (off-peak/daytime/peak).

        Publishes BOTH usage (kWh) and cost ($) statistics per window.
        Only applies to tariffs with a time-of-use split (Tariff 11);
        flat tariffs like Tariff 33 (controlled load) are skipped.
        """

        if tariff not in self._settings.tou_tariffs:
            return
        assert self._account_id is not None
        readings = self._ledger.readings_from(self._account_id, tariff, None)
        if not readings:
            return
        periods = self._ledger.rate_periods(self._account_id, tariff)

        def rate_for(interval_start: datetime) -> Decimal:
            period = min(
                (
                    p
                    for p in periods
                    if p.usage_effective_at <= interval_start
                ),
                key=lambda p: p.usage_effective_at,
                default=None,
            )
            if period is None:
                if self._settings.backfill_current_rate and periods:
                    period = max(
                        periods, key=lambda p: p.usage_effective_at
                    )
                else:
                    return Decimal("0")
            return period.per_kwh_aud

        buckets = split_by_window(readings)
        for window in TOU_WINDOWS:
            window_readings = buckets[window]
            if not window_readings:
                continue
            points = tou_statistic_points(window_readings)
            if earliest is not None:
                points = [p for p in points if p.start >= earliest]
            if not points:
                continue
            logger.info(
                "ToU for %s: %d points to import (statistic %s).",
                tariff,
                len(points),
                tou_statistic_id(self._account_id, tariff, window),
            )
            await self._import(
                errors,
                StatisticMetadata(
                    statistic_id=tou_statistic_id(
                        self._account_id, tariff, window
                    ),
                    name=f"Ergon {tariff} {window}",
                    unit_class="energy",
                    unit_of_measurement="kWh",
                ),
                points,
            )

            cost_points = tou_cost_points(window_readings, rate_for)
            if not self._settings.backfill_current_rate:
                # Non-retroactive rule: drop readings priced at 0 (before
                # the first observed boundary) BEFORE building the
                # cumulative series, so the sums never include unpriced
                # history.  Rebuild from the surviving readings only.
                priced = [
                    r
                    for r in window_readings
                    if rate_for(r.interval_start) > 0
                ]
                if priced:
                    cost_points = tou_cost_points(priced, rate_for)
                else:
                    cost_points = []
            if earliest is not None:
                cost_points = [p for p in cost_points if p.start >= earliest]
            if not cost_points:
                continue
            logger.info(
                "ToU costs for %s: %d points to import (statistic %s).",
                tariff,
                len(cost_points),
                tou_statistic_id(self._account_id, tariff, window) + "_cost",
            )
            await self._import(
                errors,
                StatisticMetadata(
                    statistic_id=tou_statistic_id(
                        self._account_id, tariff, window
                    )
                    + "_cost",
                    name=f"Ergon {tariff} {window} cost",
                    unit_class=None,
                    unit_of_measurement=None,
                ),
                cost_points,
            )

    async def _publish_costs(
        self, errors: list[str], tariff: str, earliest: datetime | None
    ) -> None:
        assert self._account_id is not None
        periods = self._ledger.rate_periods(self._account_id, tariff)
        if not periods:
            logger.info(
                "Costs for %s: no rate periods recorded; skipping.", tariff
            )
            return
        readings = self._ledger.readings_from(self._account_id, tariff, None)
        components = calculate_costs(
            readings,
            periods,
            backfill_current_rate=self._settings.backfill_current_rate,
            supply_start_date=self._effective_supply_start_date(),
        )
        logger.info(
            "Costs for %s: %d rate periods, %d readings, %d components.",
            tariff,
            len(periods),
            len(readings),
            len(components),
        )
        if earliest is None:
            if not components:
                return
            replace_from = min(component.interval_start for component in components)
        else:
            replace_from = earliest
        applicable = [c for c in components if c.interval_start >= replace_from]
        if not applicable:
            logger.info(
                "Costs for %s: 0 components at/after %s; nothing to import.",
                tariff,
                replace_from.isoformat(),
            )
            return
        self._ledger.replace_cost_components_from(
            self._account_id, tariff, replace_from, applicable
        )
        all_points = cost_statistic_points(
            self._ledger.cost_components_from(self._account_id, tariff, None)
        )
        cost_points = [p for p in all_points if p.start >= replace_from]
        logger.info(
            "Costs for %s: %d cost points to import (statistic %s_cost).",
            tariff,
            len(cost_points),
            statistic_id(self._account_id, tariff),
        )
        if cost_points:
            await self._import(
                errors,
                StatisticMetadata(
                    statistic_id=statistic_id(self._account_id, tariff) + "_cost",
                    name=f"Ergon {tariff} cost",
                    unit_class=None,
                    unit_of_measurement=None,
                ),
                cost_points,
            )

    async def _import(
        self, errors: list[str], metadata: StatisticMetadata, points: list[StatisticPoint]
    ) -> None:
        try:
            await self._home_assistant.import_statistics(metadata, points)
        except ErgonError as error:
            errors.append(self._sanitize(error))
            raise
        self._ledger.mark_imported(metadata.statistic_id, points[-1].start)

    def _note_scope(self, result: FetchResult) -> None:
        if self._account_id is None:
            self._account_id = result.account_id
        if not self._tariffs:
            seen: dict[str, None] = {}
            for reading in result.readings:
                seen.setdefault(reading.tariff, None)
            self._tariffs = tuple(seen)

    def _restore_backfill_scope(self) -> None:
        if self._account_id is None:
            self._account_id = self._ledger.any_account_id()
        saved_rates = self._ledger.rate_scope(self._account_id)
        if saved_rates is not None:
            self._account_id, saved_tariffs = saved_rates
            if not self._tariffs:
                self._tariffs = saved_tariffs
        elif self._account_id is not None and not self._tariffs:
            self._tariffs = self._ledger.distinct_tariffs(self._account_id)

    def _report_gaps(self) -> tuple[str, ...]:
        if self._account_id is None:
            return ()
        gaps: list[str] = []
        for tariff in self._tariffs:
            periods = self._ledger.rate_periods(self._account_id, tariff)
            if not periods:
                continue
            boundary = min(period.usage_effective_at for period in periods)
            unpriced = sum(
                1
                for point in self._ledger.points_from(self._account_id, tariff, None)
                if point.start < boundary
            )
            if unpriced:
                gaps.append(
                    f"{tariff}: {unpriced} interval(s) before first effective rate"
                )
        return tuple(gaps)

    def _today_brisbane(self) -> date:
        return self._now_func().astimezone(BRISBANE).date()

    def _record_portal_error(
        self, error: ErgonError, errors: list[str], *, backfill_remaining: str | None = None
    ) -> None:
        message = self._sanitize(error)
        errors.append(message)
        if isinstance(error, AuthenticationError):
            values = {PORTAL_PAUSE_KEY: message}
            if backfill_remaining is not None:
                values[BACKFILL_RESUME_DAYS] = backfill_remaining
            self._ledger.set_runtime_values(values)
            self._pending.clear()

    @staticmethod
    def _sanitize(error: ErgonError) -> str:
        return f"{error.code}: {error.safe_message}"


def _earliest(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)
