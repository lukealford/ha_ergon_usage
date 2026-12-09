# Ergon Usage — Home Assistant Add-on

Securely collect and view Ergon Electricity electricity usage in Home Assistant.

The add-on logs in to the Ergon Energy customer portal with Playwright, discovers
your account and tariffs, fetches current rates, recent usage, and historical
usage, then imports the results into Home Assistant as long-term
statistics. A built-in web panel (via ingress) shows account, tariff, rate, and
sync status — never your credentials.

## What it does

- Discovers the single `A-...` account on the Ergon portal and its tariffs.
- Tracks each tariff's per-kWh rates (with effective-date boundaries) and daily
  supply price.
- Imports hourly energy usage per tariff as Home Assistant statistics named
  `ergon:<tariff>` and per-tariff cost statistics named `ergon:<tariff>_cost`.
- Publishes the latest saved usage rate (AUD/kWh) and daily supply charge
  (AUD/day) as Home Assistant sensors for each tariff. Find them under
  **Developer tools → States** as `sensor.ergon_<account>_<tariff>_usage_rate`
  and `sensor.ergon_<account>_<tariff>_daily_supply_rate`. If Ergon omits a
  daily supply charge, that sensor shows `unavailable`. The add-on recreates
  these states after a Home Assistant restart on its next sync or republish.
- Seeds historical usage from an Ergon NEM12 export.
- Re-syncs every `poll_interval_hours` for today and the previous three Brisbane
  days. Each sync checks those three completed days for all 24 hourly readings
  per tracked tariff and fetches incomplete days individually. Empty days can
  be retried while they remain in that window.
- **Reset backfill** explicitly queues a fresh portal fetch for the selected
  dates, including dates outside the recent window. These requests run in
  bounded batches, newest first, and resume across restarts.
- Refreshes saved tariff rates once per Brisbane day. If a refresh fails
  without pausing portal access, the add-on keeps using the saved rates
  until the next day.
- Exposes `/health` and a sanitized `/api/status` on the ingress port.

## Installing (add-on store — NOT HACS)

This is a Home Assistant **add-on**. HACS does not support add-ons and is not
used here.

1. In Home Assistant, open **Settings → Add-ons → Add-on Store**.
2. Open the top-right menu and choose **Repositories** and add
   `https://github.com/lukealford/ha_ergon_usage`.
3. Refresh the store, find **Ergon Usage**, and click **Install**.

The add-on lives at the root of the repository (single add-on layout), so the
store discovers it directly from the repository URL; no subfolder selection is
needed.

(If you have the repository checked out on the Home Assistant machine, you can
add the local path as a repository instead.)

## Configuration options

| Option                  | Type     | Range    | Default | Description                                                 |
| ----------------------- | -------- | -------- | ------- | ----------------------------------------------------------- |
| `ergon_email`           | email    | required | —       | Ergon portal login email (stored only in add-on config).    |
| `ergon_password`        | password | required | —       | Ergon portal login password (stored only in add-on config). |
| `poll_interval_hours`   | int      | 6–48     | 12      | Hours between rolling re-syncs.                             |
| `initial_history_days`  | int      | 1–730    | 365     | Legacy option retained for existing configurations. Recent sync checks three completed days. |
| `backfill_batch_days`   | int      | 1–60     | 30      | Days processed per backfill batch, including explicit refreshes. |
| `request_delay_seconds` | int      | 0–60     | 3       | Delay between portal requests.                              |
| `retry_limit`           | int      | 0–10     | 5       | Retries per failed portal request.                          |
| `tariff_name_overrides` | str     | —        | `{}`     | JSON map of Ergon tariff names to friendly statistic names. |
| `backfill_current_rate` | bool     | —        | `false`  | Price usage recorded before the first observed rate boundary at the current rate (estimate). |
| `tou_tariffs`           | str      | —        | `Tariff 11` | Comma-separated tariffs split into off-peak (9pm–11am), daytime (11am–4pm), and peak (4pm–9pm) statistics. |
| `supply_start_date`     | str      | YYYY-MM-DD | *(blank)* | Back-charge the daily supply charge from this date so HA's period total reconciles with your Ergon bill. |
| `bill_day_of_month`     | int      | 0–28    | `0`      | Day of month your Ergon bill period starts. Set this and supply costs automatically reconcile each billing rollover — no monthly maintenance. Overrides `supply_start_date`. |

### Billing-period reconciliation (`bill_day_of_month`)

Ergon bills are monthly with a fixed period day (e.g. the 11th → the 10th).
HA can only charge supply from the day rates were first observed, so the
first bill period after installing the add-on will be missing supply
charges for earlier days.

**Recommended setup:** set `bill_day_of_month` to your period's start day
(e.g. `11`). The add-on then automatically:

1. Computes the current billing period start each run (handling short
   months by clamping to the month's last day).
2. Back-charges the daily supply rate from that period start.
3. On each billing rollover, reconciles costs once so HA's running total
   always reflects the **current** bill period — no manual date updates.

The alternative `supply_start_date` pins a fixed date (e.g.
`2026-08-11`); you would update it and reset cost data manually each
rollover. Prefer `bill_day_of_month`.

## Safe first-run procedure (recommended)

1. Configure credentials and start the add-on. The first sync fetches tariff
   rates and recent usage.
2. Confirm in the status panel: one `A-...` account, your expected tariffs, the
   displayed per-kWh and supply prices, 24 hourly values per tariff (allowing
   gaps the portal itself reports), and correct Brisbane timestamps.
3. Confirm no costs appear before the first observed rate boundary, and that
   Home Assistant received the statistics
   (`Developer tools → Statistics`, or query `recorder/import_statistics` results).
4. In **Energy Dashboard**, select each `ergon:*` energy statistic as a grid
   source and the matching `ergon:*_cost` statistic where costs are tracked.
5. Import an Ergon NEM12 export to seed history and enable recent gap retries.

## Cost boundaries

Cost statistics begin only at the first observed rate boundary for each tariff —
rates are only known from the moment the portal exposes them. Backfilled
readings after that boundary **are costed**; usage earlier than the first
observed rate remains energy-only.

## Status UI

The add-on's ingress panel (Sidebar → Ergon Usage) shows the discovered
account, tariff names with current per-kWh and supply prices, the most recent
sync timestamp, and sync progress. The same data is served sanitized at
`/api/status`; credentials and tokens are never included and are redacted from
all log output.

## Importing historical usage from CSV

Once the add-on knows your Ergon account, open **Maintenance** on the
dashboard, choose that account's Ergon NEM12 CSV, and select **Import CSV**.
The importer maps E1 to Tariff 11 and E2 to Tariff 33, then sums the meter
intervals into Brisbane hourly readings. It adds missing hours to the existing
history, keeps saved values on overlap, and republishes the affected Home
Assistant statistics. It can run while portal sync is paused.

If you already uploaded an export in version 0.6.0, re-importing that file
records the initial history import for this version. Saved hours are retained.

The upload accepts one site's NEM12 file up to 8 MiB. NEM13 exports contain
cumulative readings and cannot supply hourly history.

## Troubleshooting

Failures surface as sanitized error categories:

- `authentication_error` — sign-in or portal access failed.
- `account_discovery_error` — could not identify the Ergon account.
- `extraction_error` (retryable) — usage/rate data could not be extracted.
- `import_error` — Home Assistant statistics import failed.

Check the add-on log (**Log** tab) for the category and safe message. Data is
stored in `/data/ergon_usage.sqlite3`; removing the add-on's data resets state.

An authentication error pauses Ergon synchronization across restarts.
Pending history stays queued. If Ergon reports a lockout, wait for the
lockout to end and confirm you can sign in to Ergon. Then select **Resume
sync** on the add-on dashboard. If the pause interrupted backfill, the add-on
continues that batch from the interrupted day before the next regular sync.

Portal access warnings log the sync stage, the detected signal, and the HTTP
status when available. This records what the add-on observed without exposing
credentials, cookies, or portal response bodies.
On a sign-in wait failure, the `Ergon sign-in page` entry adds the checkpoint,
page category, and a list of recognized HTML elements. It omits raw HTML,
page text, full URLs, and form values.

## Architecture

- `app/main.py` — entry point: settings, logging redaction, web server, signals.
- `app/coordinator.py` — sync/backfill orchestration and lifecycle.
- `app/ergon.py` — Playwright portal client (login, discovery, extraction).
- `app/extractor.py` / `app/normalize.py` — HTML/JSON extraction and normalization.
- `app/tariff_rates.py` / `app/costs.py` — rate boundaries and cost computation.
- `app/ledger.py` — SQLite persistence and idempotency.
- `app/home_assistant.py` — Supervisor WebSocket statistics import.
- `app/web.py` — `/health` and sanitized `/api/status`.

## Development and testing

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python -m compileall -q app
```

The container image is defined by `Dockerfile`/`build.yaml` (multi-arch:
amd64, aarch64) and starts via `run.sh`.

## License

Distributed under the repository's license terms. Ergon credentials never leave
your Home Assistant instance.
