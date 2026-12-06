"""Transactional SQLite persistence for readings and synchronization progress."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
from typing import Iterator, Sequence
from uuid import uuid4

from .models import CostComponent, RatePeriod, StatisticPoint, TariffRate, UsageReading
from .normalize import effective_supply_boundary, effective_usage_boundary

# After this many empty fetches a backfill day is marked complete so
# genuinely-empty days stop being retried every batch.
EMPTY_DAY_ATTEMPT_LIMIT = 5


def _utc_datetime(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware.")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return _utc_datetime(value, "timestamp").isoformat()


def _from_timestamp(value: str) -> datetime:
    return _utc_datetime(datetime.fromisoformat(value), "timestamp")


def _require_text(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not (cleaned := value.strip()):
        raise ValueError(f"{field_name} must be a non-empty string.")
    return cleaned


def _require_day(value: date, field_name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError(f"{field_name} must be a date.")
    return value


@dataclass(frozen=True, slots=True)
class UpsertResult:
    new: int
    unchanged: int
    corrected: int
    earliest_changed: datetime | None


@dataclass(frozen=True, slots=True)
class RateUpsertResult:
    changed: int
    unchanged: int
    earliest_changed: datetime | None

    @property
    def earliest_affected_boundary(self) -> datetime | None:
        """The earliest effective rate boundary requiring recalculation."""

        return self.earliest_changed


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    imports: dict[str, datetime]
    completed_backfill_days: int


class Ledger:
    """Own the durable, atomic state used by each Ergon synchronization run."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    @classmethod
    def open(cls, path: Path) -> "Ledger":
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS readings (
                account_id TEXT NOT NULL,
                tariff TEXT NOT NULL,
                interval_start TEXT NOT NULL,
                kwh TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (account_id, tariff, interval_start)
            );
            CREATE TABLE IF NOT EXISTS tariff_rates (
                account_id TEXT NOT NULL,
                tariff TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                per_kwh_aud TEXT NOT NULL,
                daily_supply_aud TEXT,
                PRIMARY KEY (account_id, tariff, observed_at)
            );
            CREATE TABLE IF NOT EXISTS cost_components (
                account_id TEXT NOT NULL,
                tariff TEXT NOT NULL,
                interval_start TEXT NOT NULL,
                usage_aud TEXT NOT NULL,
                supply_aud TEXT NOT NULL,
                PRIMARY KEY (account_id, tariff, interval_start)
            );
            CREATE TABLE IF NOT EXISTS backfill_days (
                day TEXT PRIMARY KEY,
                completed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS backfill_refreshes (
                day TEXT PRIMARY KEY,
                token TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS empty_backfill_attempts (
                day TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                last_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS imports (
                statistic_id TEXT PRIMARY KEY,
                through_timestamp TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS runtime_status (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        return cls(connection)

    def close(self) -> None:
        self._connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._connection.rollback()
            raise
        else:
            self._connection.commit()

    def upsert_readings(
        self, readings: Sequence[UsageReading], *, preserve_existing: bool = False
    ) -> UpsertResult:
        new = unchanged = corrected = 0
        earliest_changed: datetime | None = None
        with self._transaction():
            for reading in readings:
                if not isinstance(reading, UsageReading):
                    raise TypeError("readings must contain UsageReading values.")
                row = self._connection.execute(
                    """
                    SELECT kwh FROM readings
                    WHERE account_id = ? AND tariff = ? AND interval_start = ?
                    """,
                    (reading.account_id, reading.tariff, _timestamp(reading.interval_start)),
                ).fetchone()
                if row is None:
                    new += 1
                    self._connection.execute(
                        """
                        INSERT INTO readings (account_id, tariff, interval_start, kwh, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            reading.account_id,
                            reading.tariff,
                            _timestamp(reading.interval_start),
                            str(reading.kwh),
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )
                    earliest_changed = _earlier(earliest_changed, reading.interval_start)
                elif preserve_existing or Decimal(row["kwh"]) == reading.kwh:
                    unchanged += 1
                else:
                    corrected += 1
                    self._connection.execute(
                        """
                        UPDATE readings SET kwh = ?, updated_at = ?
                        WHERE account_id = ? AND tariff = ? AND interval_start = ?
                        """,
                        (
                            str(reading.kwh),
                            datetime.now(timezone.utc).isoformat(),
                            reading.account_id,
                            reading.tariff,
                            _timestamp(reading.interval_start),
                        ),
                    )
                    earliest_changed = _earlier(earliest_changed, reading.interval_start)
        return UpsertResult(new, unchanged, corrected, earliest_changed)

    def points_from(
        self, account_id: str, tariff: str, earliest: datetime | None
    ) -> list[StatisticPoint]:
        account_id = _require_text(account_id, "account_id")
        tariff = _require_text(tariff, "tariff")
        earliest_timestamp = _timestamp(earliest) if earliest is not None else None
        rows = self._connection.execute(
            """
            SELECT interval_start, kwh FROM readings
            WHERE account_id = ? AND tariff = ?
            ORDER BY interval_start
            """,
            (account_id, tariff),
        ).fetchall()
        cumulative = Decimal("0")
        points: list[StatisticPoint] = []
        for row in rows:
            cumulative += Decimal(row["kwh"])
            if earliest_timestamp is None or row["interval_start"] >= earliest_timestamp:
                points.append(StatisticPoint(_from_timestamp(row["interval_start"]), cumulative))
        return points

    def record_rates(self, rates: Sequence[TariffRate]) -> RateUpsertResult:
        """Record portal rate observations as stable rate periods.

        The portal re-observes the SAME prices with a fresh timestamp on
        every fetch.  Re-observing an unchanged price must NOT create a new
        period: instead the latest period for that tariff is refreshed
        (its ``observed_at`` moves forward) so cost/supply boundaries stay
        stable.  Only a genuine price change inserts a new period.
        """

        changed = unchanged = 0
        earliest_changed: datetime | None = None
        with self._transaction():
            for rate in rates:
                if not isinstance(rate, TariffRate):
                    raise TypeError("rates must contain TariffRate values.")
                observed_at = _timestamp(rate.observed_at)

                existing_at_observed = self._connection.execute(
                    """
                    SELECT observed_at, per_kwh_aud, daily_supply_aud
                    FROM tariff_rates
                    WHERE account_id = ? AND tariff = ? AND observed_at = ?
                    """,
                    (rate.account_id, rate.tariff, observed_at),
                ).fetchone()
                if (
                    existing_at_observed is not None
                    and _rate_values_match(existing_at_observed, rate)
                ):
                    unchanged += 1
                    continue

                latest = self._connection.execute(
                    """
                    SELECT observed_at, per_kwh_aud, daily_supply_aud
                    FROM tariff_rates
                    WHERE account_id = ? AND tariff = ?
                    ORDER BY observed_at DESC
                    LIMIT 1
                    """,
                    (rate.account_id, rate.tariff),
                ).fetchone()
                if latest is not None and _rate_values_match(latest, rate):
                    # Same price as the latest period: refresh its
                    # observation timestamp instead of adding a duplicate.
                    self._connection.execute(
                        """
                        UPDATE tariff_rates SET observed_at = ?
                        WHERE account_id = ? AND tariff = ? AND observed_at = ?
                        """,
                        (
                            observed_at,
                            rate.account_id,
                            rate.tariff,
                            latest["observed_at"],
                        ),
                    )
                    unchanged += 1
                    continue

                changed += 1
                values = (
                    str(rate.per_kwh_aud),
                    _decimal_text(rate.daily_supply_aud),
                )
                self._connection.execute(
                    """
                    INSERT INTO tariff_rates (
                        account_id, tariff, observed_at, per_kwh_aud, daily_supply_aud
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, tariff, observed_at) DO UPDATE SET
                        per_kwh_aud = excluded.per_kwh_aud,
                        daily_supply_aud = excluded.daily_supply_aud
                    """,
                    (rate.account_id, rate.tariff, observed_at, *values),
                )
                boundary = _rate_change_boundary(
                    existing_at_observed, latest, rate
                )
                if boundary is not None:
                    earliest_changed = _earlier(earliest_changed, boundary)
        return RateUpsertResult(changed, unchanged, earliest_changed)

    def latest_rate_observation(self, account_id: str) -> datetime | None:
        """Newest rate observation time for an account, or None."""

        account_id = _require_text(account_id, "account_id")
        row = self._connection.execute(
            """
            SELECT MAX(observed_at) AS latest FROM tariff_rates
            WHERE account_id = ?
            """,
            (account_id,),
        ).fetchone()
        if row is None or row["latest"] is None:
            return None
        return _from_timestamp(row["latest"])

    def rate_periods(self, account_id: str, tariff: str) -> list[RatePeriod]:
        tariff = _require_text(tariff, "tariff")
        rows = self._connection.execute(
            """
            SELECT observed_at, per_kwh_aud, daily_supply_aud FROM tariff_rates
            WHERE account_id = ? AND tariff = ?
            ORDER BY observed_at
            """,
            (account_id, tariff),
        ).fetchall()
        return [
            RatePeriod(
                account_id,
                tariff,
                effective_usage_boundary(observed_at := _from_timestamp(row["observed_at"])),
                effective_supply_boundary(observed_at),
                Decimal(row["per_kwh_aud"]),
                Decimal(row["daily_supply_aud"]) if row["daily_supply_aud"] is not None else None,
            )
            for row in rows
        ]

    def rate_scope(self, account_id: str | None) -> tuple[str, tuple[str, ...]] | None:
        """Return the saved rate tariffs for an account, or the sole saved account."""
        query = "SELECT DISTINCT account_id, tariff FROM tariff_rates"
        parameters: tuple[str, ...] = ()
        if account_id is not None:
            query += " WHERE account_id = ?"
            parameters = (account_id,)
        rows = self._connection.execute(query + " ORDER BY tariff", parameters).fetchall()
        accounts = {str(row["account_id"]) for row in rows}
        if len(accounts) != 1:
            return None
        return accounts.pop(), tuple(str(row["tariff"]) for row in rows)

    def readings_from(
        self, account_id: str, tariff: str, earliest: datetime | None
    ) -> list[UsageReading]:
        """Return stored readings for one account/tariff, optionally bounded."""

        account_id = _require_text(account_id, "account_id")
        tariff = _require_text(tariff, "tariff")
        earliest_timestamp = _timestamp(earliest) if earliest is not None else None
        query = """
            SELECT interval_start, kwh FROM readings
            WHERE account_id = ? AND tariff = ?
        """
        parameters: tuple[str, ...] = (account_id, tariff)
        if earliest_timestamp is not None:
            query += " AND interval_start >= ?"
            parameters += (earliest_timestamp,)
        query += " ORDER BY interval_start"
        rows = self._connection.execute(query, parameters).fetchall()
        return [
            UsageReading(
                account_id, tariff, _from_timestamp(row["interval_start"]), Decimal(row["kwh"])
            )
            for row in rows
        ]

    def distinct_tariffs(self, account_id: str) -> tuple[str, ...]:
        """Return every tariff with stored readings for an account."""

        account_id = _require_text(account_id, "account_id")
        rows = self._connection.execute(
            """
            SELECT DISTINCT tariff FROM readings
            WHERE account_id = ?
            ORDER BY tariff
            """,
            (account_id,),
        ).fetchall()
        return tuple(str(row["tariff"]) for row in rows)

    def any_account_id(self) -> str | None:
        """Return the single account with stored readings, if any."""

        rows = self._connection.execute(
            "SELECT DISTINCT account_id FROM readings"
        ).fetchall()
        if len(rows) != 1:
            return None
        return str(rows[0]["account_id"])

    def get_runtime(self, key: str) -> str | None:
        """Return a persisted runtime value, or None."""

        row = self._connection.execute(
            "SELECT value FROM runtime_status WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_runtime(self, key: str, value: str) -> None:
        """Persist a runtime value across restarts."""
        self.set_runtime_values({key: value})

    def set_runtime_values(self, values: dict[str, str]) -> None:
        """Persist related runtime values in one transaction."""
        rows = [(_require_text(key, "key"), value) for key, value in values.items()]
        with self._transaction():
            self._connection.executemany(
                """
                INSERT INTO runtime_status (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                rows,
            )

    def cost_components_from(
        self, account_id: str, tariff: str, earliest: datetime | None
    ) -> list[CostComponent]:
        account_id = _require_text(account_id, "account_id")
        tariff = _require_text(tariff, "tariff")
        earliest_timestamp = _timestamp(earliest) if earliest is not None else None
        query = """
            SELECT interval_start, usage_aud, supply_aud FROM cost_components
            WHERE account_id = ? AND tariff = ?
        """
        parameters: tuple[str, ...] = (account_id, tariff)
        if earliest_timestamp is not None:
            query += " AND interval_start >= ?"
            parameters += (earliest_timestamp,)
        query += " ORDER BY interval_start"
        rows = self._connection.execute(query, parameters).fetchall()
        return [
            CostComponent(
                account_id,
                tariff,
                _from_timestamp(row["interval_start"]),
                Decimal(row["usage_aud"]),
                Decimal(row["supply_aud"]),
            )
            for row in rows
        ]

    def replace_cost_components_from(
        self,
        account_id: str,
        tariff: str,
        earliest: datetime,
        components: Sequence[CostComponent],
    ) -> None:
        account_id = _require_text(account_id, "account_id")
        tariff = _require_text(tariff, "tariff")
        earliest = _utc_datetime(earliest, "earliest")
        seen: set[datetime] = set()
        for component in components:
            if not isinstance(component, CostComponent):
                raise TypeError("components must contain CostComponent values.")
            if (component.account_id, component.tariff) != (account_id, tariff):
                raise ValueError("components must belong to the supplied account and tariff.")
            if component.interval_start < earliest:
                raise ValueError("components must not precede earliest.")
            if component.interval_start in seen:
                raise ValueError("components must not contain duplicate interval starts.")
            seen.add(component.interval_start)
        with self._transaction():
            self._connection.execute(
                """
                DELETE FROM cost_components
                WHERE account_id = ? AND tariff = ? AND interval_start >= ?
                """,
                (account_id, tariff, _timestamp(earliest)),
            )
            self._connection.executemany(
                """
                INSERT INTO cost_components (
                    account_id, tariff, interval_start, usage_aud, supply_aud
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        component.account_id,
                        component.tariff,
                        _timestamp(component.interval_start),
                        str(component.usage_aud),
                        str(component.supply_aud),
                    )
                    for component in components
                ],
            )

    def mark_imported(self, statistic_id: str, through: datetime) -> None:
        statistic_id = _require_text(statistic_id, "statistic_id")
        through = _utc_datetime(through, "through")
        with self._transaction():
            row = self._connection.execute(
                "SELECT through_timestamp FROM imports WHERE statistic_id = ?", (statistic_id,)
            ).fetchone()
            if row is None or _from_timestamp(row["through_timestamp"]) < through:
                self._connection.execute(
                    """
                    INSERT INTO imports (statistic_id, through_timestamp) VALUES (?, ?)
                    ON CONFLICT(statistic_id) DO UPDATE SET through_timestamp = excluded.through_timestamp
                    """,
                    (statistic_id, _timestamp(through)),
                )

    def pending_backfill(self, start: date, end: date, *, include_older_refreshes: bool = False) -> list[date]:
        start = _require_day(start, "start")
        end = _require_day(end, "end")
        if end < start:
            raise ValueError("end must not precede start.")
        completed = {
            date.fromisoformat(row["day"])
            for row in self._connection.execute(
                "SELECT day FROM backfill_days WHERE day >= ? AND day < ?", (start.isoformat(), end.isoformat())
            )
        }
        pending: list[date] = []
        if include_older_refreshes:
            pending.extend(
                date.fromisoformat(row["day"])
                for row in self._connection.execute(
                    "SELECT day FROM backfill_refreshes WHERE day < ? ORDER BY day",
                    (start.isoformat(),),
                )
            )
        day = start
        while day < end:
            if day not in completed:
                pending.append(day)
            day = date.fromordinal(day.toordinal() + 1)
        return pending

    def has_complete_day(
        self, account_id: str, tariffs: Sequence[str], start: datetime
    ) -> bool:
        """Check that each tracked tariff has a reading at every hourly boundary."""
        if not tariffs:
            return False
        expected = {_timestamp(start + timedelta(hours=hour)) for hour in range(24)}
        start_timestamp = _timestamp(start)
        end = _timestamp(start + timedelta(days=1))
        for tariff in tariffs:
            rows = self._connection.execute(
                """
                SELECT interval_start FROM readings
                WHERE account_id = ? AND tariff = ? AND interval_start >= ?
                AND interval_start < ?
                """,
                (account_id, tariff, start_timestamp, end),
            )
            if not expected.issubset(row["interval_start"] for row in rows):
                return False
        return True

    def backfill_refresh_token(self, day: date) -> str | None:
        day = _require_day(day, "day")
        row = self._connection.execute(
            "SELECT token FROM backfill_refreshes WHERE day = ?", (day.isoformat(),)
        ).fetchone()
        return str(row["token"]) if row is not None else None

    def complete_backfill(self, day: date, *, refresh_token: str | None = None) -> bool:
        day = _require_day(day, "day")
        with self._transaction():
            if self.backfill_refresh_token(day) != refresh_token:
                return False
            self._checkpoint_backfill(day)
        return True

    def _checkpoint_backfill(self, day: date) -> None:
        self._connection.execute(
            """
            INSERT INTO backfill_days (day, completed_at) VALUES (?, ?)
            ON CONFLICT(day) DO NOTHING
            """,
            (day.isoformat(), datetime.now(timezone.utc).isoformat()),
        )
        self._connection.execute(
            "DELETE FROM backfill_refreshes WHERE day = ?", (day.isoformat(),)
        )

    def record_empty_backfill(self, day: date, *, refresh_token: str | None = None) -> int | None:
        """Count one more empty-fetch for a day; return the attempt count.

        An empty backfill fetch is NOT completed: the day stays pending so a
        later batch retries it (Ergon data lag, or a chart render failure on
        low-memory hosts).  After EMPTY_DAY_ATTEMPT_LIMIT attempts the day is
        marked complete to stop endless retries of genuinely empty days.
        Return None if a newer refresh request superseded the fetch.
        """

        day = _require_day(day, "day")
        with self._transaction():
            if self.backfill_refresh_token(day) != refresh_token:
                return None
            self._connection.execute(
                """
                INSERT INTO empty_backfill_attempts (day, attempts, last_at)
                VALUES (?, 1, ?)
                ON CONFLICT(day) DO UPDATE SET
                    attempts = attempts + 1, last_at = excluded.last_at
                """,
                (day.isoformat(), datetime.now(timezone.utc).isoformat()),
            )
            row = self._connection.execute(
                "SELECT attempts FROM empty_backfill_attempts WHERE day = ?",
                (day.isoformat(),),
            ).fetchone()
            attempts = int(row["attempts"])
            if attempts >= EMPTY_DAY_ATTEMPT_LIMIT:
                self._checkpoint_backfill(day)
        return attempts

    def reset_backfill(self, start: date, end: date) -> int:
        """Request fresh portal readings and clear backfill markers in a range.

        Readings, rates, costs, and import checkpoints are untouched: only
        the 'this day is done' bookkeeping is cleared, so the next runs
        re-fetch those days.  Returns the number of days cleared.
        """

        start = _require_day(start, "start")
        end = _require_day(end, "end")
        if end < start:
            raise ValueError("end must not precede start.")
        token = uuid4().hex
        with self._transaction():
            cursor = self._connection.execute(
                """
                DELETE FROM backfill_days
                WHERE day >= ? AND day < ?
                """,
                (start.isoformat(), end.isoformat()),
            )
            cleared = cursor.rowcount
            self._connection.execute(
                """
                DELETE FROM empty_backfill_attempts
                WHERE day >= ? AND day < ?
                """,
                (start.isoformat(), end.isoformat()),
            )
            self._connection.executemany(
                """
                INSERT INTO backfill_refreshes (day, token) VALUES (?, ?)
                ON CONFLICT(day) DO UPDATE SET token = excluded.token
                """,
                (
                    ((start + timedelta(days=offset)).isoformat(), token)
                    for offset in range((end - start).days)
                ),
            )
        return cleared

    def reset_cost_data(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> int:
        """Delete rate periods and cost components; keep readings.

        With no bounds, deletes ALL rate rows and cost components (full
        rebuild on the next sync).  With ``start``/``end``, only cost
        components inside the Brisbane-day window ``start <= t < end`` are
        removed, and rate rows are left intact (rate boundaries outside
        the window are unaffected).  Returns the number of rate rows
        removed (0 when scoped to costs only).
        """

        if start is None and end is None:
            with self._transaction():
                rates = self._connection.execute("DELETE FROM tariff_rates")
                self._connection.execute("DELETE FROM cost_components")
            return rates.rowcount if rates.rowcount is not None else 0
        if start is None or end is None:
            raise ValueError("start and end must both be provided.")
        start = _utc_datetime(start, "start")
        end = _utc_datetime(end, "end")
        if end < start:
            raise ValueError("end must not precede start.")
        with self._transaction():
            self._connection.execute(
                """
                DELETE FROM cost_components
                WHERE interval_start >= ? AND interval_start < ?
                """,
                (_timestamp(start), _timestamp(end)),
            )
        return 0

    def status(self) -> StatusSnapshot:
        rows = self._connection.execute(
            "SELECT statistic_id, through_timestamp FROM imports ORDER BY statistic_id"
        ).fetchall()
        completed = self._connection.execute("SELECT COUNT(*) AS count FROM backfill_days").fetchone()
        return StatusSnapshot(
            imports={row["statistic_id"]: _from_timestamp(row["through_timestamp"]) for row in rows},
            completed_backfill_days=completed["count"],
        )

    def last_supply_period_start(self) -> str | None:
        """Brisbane date (ISO) for which supply was last reconciled."""

        return self.get_runtime("supply_period_start")

    def set_supply_period_start(self, value: str) -> None:
        self.set_runtime("supply_period_start", value)


def _earlier(current: datetime | None, candidate: datetime) -> datetime:
    return candidate if current is None or candidate < current else current


def _decimal_text(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _rate_values_match(row: sqlite3.Row, rate: TariffRate) -> bool:
    stored_supply = Decimal(row["daily_supply_aud"]) if row["daily_supply_aud"] is not None else None
    return Decimal(row["per_kwh_aud"]) == rate.per_kwh_aud and stored_supply == rate.daily_supply_aud


def _rate_change_boundary(
    existing: sqlite3.Row | None, previous: sqlite3.Row | None, rate: TariffRate
) -> datetime | None:
    if existing is not None:
        if Decimal(existing["per_kwh_aud"]) != rate.per_kwh_aud:
            return effective_usage_boundary(rate.observed_at)
        existing_supply = (
            Decimal(existing["daily_supply_aud"])
            if existing["daily_supply_aud"] is not None
            else None
        )
        if existing_supply != rate.daily_supply_aud:
            return effective_supply_boundary(rate.observed_at)
        return None
    if previous is None or Decimal(previous["per_kwh_aud"]) != rate.per_kwh_aud:
        return effective_usage_boundary(rate.observed_at)
    previous_supply = (
        Decimal(previous["daily_supply_aud"]) if previous["daily_supply_aud"] is not None else None
    )
    if previous_supply != rate.daily_supply_aud:
        return effective_supply_boundary(rate.observed_at)
    return None
