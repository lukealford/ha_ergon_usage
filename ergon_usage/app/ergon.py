"""Playwright-driven client for the Ergon myAccount portal.

The client owns the browser lifecycle and login flow only; retries and
delays belong to the coordinator.  Credentials, cookies, response bodies,
headers, and tokens are never logged.

Playwright is imported lazily inside the default browser factory so this
module (and the whole test suite) imports cleanly without playwright
installed.  Tests inject a ``browser_factory`` and never import playwright.
"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Awaitable, Callable, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .config import Settings
from .errors import AccountDiscoveryError, AuthenticationError, ExtractionError
from .extractor import (
    CapturedJson,
    extract_chart_payloads,
    extract_dom,
    select_usage_payload,
)
from .models import TariffRate, UsageReading
from .normalize import BRISBANE, discover_single_account
from .tariff_rates import extract_tariff_rates

logger = logging.getLogger(__name__)

LOGIN_URL = "https://login.myaccount.ergonretail.com.au/"
PORTAL_BASE = "https://myaccount.ergonretail.com.au/portal"
ROLLING_COMPLETED_DAYS = 3
USAGE_URL_TEMPLATE = PORTAL_BASE + "/{account}/tariff-metering/usage"
TARIFF_URL_TEMPLATE = PORTAL_BASE + "/{account}/tariff-metering"

# Bounded waits for the sign-in form and for the dashboard after submission.
LOGIN_WAIT_MS = 15_000
POST_SIGN_IN_WAIT_MS = 45_000
# Bounded wait (ms) for the usage page's XHR data to arrive after load.
USAGE_XHR_WAIT_MS = 15_000
# Bounded wait (ms) for the usage chart's bars to render (low-memory hosts
# render the heavy SPA significantly slower).
CHART_RENDER_WAIT_MS = 45_000
# Bounded wait (ms) for SPA content after navigation (rates/usage pages).
PAGE_LOAD_TIMEOUT_MS = 45_000
# Settle time (ms) after an interaction (click/reload) before re-checking.
CLICK_SETTLE_MS = 2_000
OFFER_CLOSE_TIMEOUT_MS = 2_000
BETTER_OFFER_TITLE = re.compile(r"\bBetter\s*Offer\b", re.IGNORECASE)
OFFER_CLOSE_NAME = re.compile(
    r"^(?:close(?: (?:dialog|modal|better offer))?|[x\u00d7\u2715\u2716])$",
    re.IGNORECASE,
)
# Generous wait (ms) for a human to solve the AWS WAF challenge in headful
# mode before the login form appears.
CHALLENGE_WAIT_MS = 300_000

# Bot protection rejects Playwright's default "HeadlessChrome" UA.  This UA
# matches the Chromium version Playwright ships with, minus the headless tag.
REALISTIC_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

# Standard stealth mitigations: keep Playwright's Chromium from looking
# automated.  Applied identically to headless and headful launches.
_LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled"]

# Runs before any page script: removes ``navigator.webdriver``, fakes a
# benign ``chrome.runtime``, and pins plugins/languages to Chromium defaults.
# Content values only, never credentials or cookies.
_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5],
});
Object.defineProperty(navigator, 'languages', {
    get: () => ['en-AU', 'en'],
});
"""

# Cookie domains worth persisting: the Ergon portal plus the AWS WAF
# challenge infrastructure that issues the aws-waf-token cookie.
_WAF_COOKIE_DOMAIN_MARKERS = ("ergonretail.com.au", "awswaf")

# Ordered, explicit selectors for the login form.  The portal's inputs are
# only distinguishable by their aria-labels ("Email Address" / "Password"),
# so those come first, with type/name/id fallbacks.  The first selector that
# resolves to an element is used.
EMAIL_SELECTORS = (
    'input[aria-label="Email Address"]',
    'input[type="email"]',
    'input[name="email"]',
    'input[id="email"]',
    'input[autocomplete="username"]',
)
PASSWORD_SELECTORS = (
    'input[aria-label="Password"]',
    'input[type="password"]',
    'input[name="password"]',
    'input[id="password"]',
    'input[autocomplete="current-password"]',
)
SUBMIT_SELECTORS = (
    'button[type="submit"]',
    'input[type="submit"]',
)
_ACCOUNT_LINK = 'a[href*="/portal/A-"]'
_VISIBLE_ACCOUNT_LINK = f"{_ACCOUNT_LINK}:visible"
_LANDING_SIGN_IN_VIEW = ", ".join(
    f"{selector}:visible" for selector in (*EMAIL_SELECTORS, _ACCOUNT_LINK)
)
_VERIFICATION_BUTTON_ID = "amzn-captcha-verify-button"
_LOCKOUT_MESSAGE = "Your account has been locked"
_POST_SIGN_IN_VIEW = (
    f"{_VISIBLE_ACCOUNT_LINK}, #{_VERIFICATION_BUTTON_ID}:visible, "
    f':text-matches("{_LOCKOUT_MESSAGE}", "i"):visible'
)


def _requires_verification(response) -> bool:
    return response is not None and response.headers.get(
        "x-amzn-waf-action", ""
    ).lower() in {"challenge", "captcha"}


def _portal_access_block(
    url: str, *, response=None, html: str = "", signed_in: bool = False
) -> tuple[str, str] | None:
    page_html = html.lower()
    if _LOCKOUT_MESSAGE.lower() in page_html:
        return "account_locked", "Ergon reports that the account is locked."
    if _requires_verification(response) or _VERIFICATION_BUTTON_ID in page_html:
        return "verification_required", "Ergon requires browser verification."
    if response is not None and response.status in {401, 403, 429}:
        return "access_denied", f"Ergon denied portal access (HTTP {response.status})."
    if signed_in:
        location = urlsplit(url)
        if location.hostname == urlsplit(LOGIN_URL).hostname or location.path == "/auth/signin":
            return "sign_in_redirect", "Ergon redirected the sync to sign in again."
    return None


def _log_portal_block(stage: str, signal: str, response) -> None:
    logger.warning(
        "Ergon portal access blocked: stage=%s signal=%s http_status=%s",
        stage,
        signal,
        response.status if response is not None else "unavailable",
    )


def _check_portal_access(
    url: str, stage: str, *, response=None, html: str = "", signed_in: bool = False
) -> None:
    """Surface an access block before parsing or retrying the page."""
    block = _portal_access_block(url, response=response, html=html, signed_in=signed_in)
    if block is not None:
        signal, message = block
        _log_portal_block(stage, signal, response)
        raise AuthenticationError(message)


class _SignInPageMarkers(HTMLParser):
    """Collect only a fixed set of structural markers from a sign-in page."""

    def __init__(self) -> None:
        super().__init__()
        self.markers: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        role = attributes.get("role")
        if tag in {"form", "iframe", "dialog", "main", "noscript"}:
            self.markers.add(tag)
        if role in {"alert", "alertdialog", "dialog"}:
            self.markers.add(role)
        if tag == "input":
            input_type = (attributes.get("type") or "").lower()
            if input_type in {"email", "password"}:
                self.markers.add(f"{input_type}_input")
        if tag == "a" and "/portal/A-" in (attributes.get("href") or ""):
            self.markers.add("account_link")
        if attributes.get("id") == _VERIFICATION_BUTTON_ID:
            self.markers.add("verification_button")


def _log_sign_in_page(stage: str, checkpoint: str, url: str, html: str | None) -> None:
    """Log a page category and marker names without emitting source HTML."""
    location = urlsplit(url)
    page_kind = "other"
    if location.hostname == urlsplit(LOGIN_URL).hostname:
        page_kind = "sign_in"
    elif location.hostname == urlsplit(PORTAL_BASE).hostname:
        if location.path.startswith("/auth/"):
            page_kind = "sign_in"
        elif location.path.startswith("/portal"):
            page_kind = "portal"
    markers = "unavailable"
    if html is not None:
        try:
            parser = _SignInPageMarkers()
            parser.feed(html)
            markers = ",".join(sorted(parser.markers)) or "none"
        except (ValueError, AssertionError):
            pass
    logger.warning(
        "Ergon sign-in page: stage=%s checkpoint=%s page=%s markers=%s",
        stage, checkpoint, page_kind, markers,
    )


async def _dismiss_better_offer(page) -> bool:
    """Close the optional tariff offer using its own X button."""
    dialog = page.locator(
        "dialog, [role='dialog'], [aria-modal='true'], .modal-content"
    ).filter(has_text=BETTER_OFFER_TITLE, visible=True)
    if not await dialog.count():
        return False
    close = dialog.get_by_role("button", name=OFFER_CLOSE_NAME).filter(visible=True)
    if await close.count() != 1:
        return False
    try:
        await close.click(timeout=OFFER_CLOSE_TIMEOUT_MS)
    except Exception:  # noqa: BLE001 - the optional offer may disappear on its own
        logger.debug("The Better Offer close button was unavailable.")
        return False
    logger.info("Closed the Ergon Better Offer dialog.")
    return True

# Walks every rendered Recharts bar shape and reads the React fiber's
# ``memoizedProps.payload`` object, which carries the hourly usage row
# (``{date, day, RTC11: ..., RTC33: ...}``).  Fiber keys are dynamic
# (``__reactFiber$*``), so they are located by prefix.  The walk hops up
# ``return``/``alternate`` links (bounded at 8) because on the live portal the
# props carrying ``payload`` sometimes sit a few fiber nodes above the shape
# element itself.  Returns ``[]`` when no payloads are found.
_RECHARTS_PAYLOAD_JS = """
() => {
    const shapes = [...document.querySelectorAll(
        '.recharts-bar-rectangle path, .recharts-bar-rectangle rect')];
    const rows = [];
    for (const el of shapes) {
        const keys = Object.keys(el).filter(k => k.startsWith('__react'));
        for (const k of keys) {
            let node = el[k];
            for (let hop = 0; hop < 8 && node; hop++) {
                const props = node.memoizedProps || node.pendingProps;
                if (props && props.payload) {
                    rows.push({
                        series: props.name || props.payload.name || null,
                        dataKey: typeof props.dataKey === 'string' ? props.dataKey : null,
                        payload: props.payload,
                    });
                    break;
                }
                node = node.return || node.alternate || null;
            }
        }
    }
    return rows;
}
"""


@dataclass(frozen=True)
class FetchResult:
    account_id: str
    readings: tuple[UsageReading, ...]
    source: Literal["structured", "chart", "dom"]


BrowserOpener = Callable[[Settings], object]


async def _first_visible(page, selectors: tuple[str, ...]) -> str:
    """Return the first selector that matches an element on the page."""

    for selector in selectors:
        if await page.locator(selector).count() > 0:
            return selector
    raise AuthenticationError("Login form fields could not be found.")


class WafTokenStore:
    """Persists portal cookies (notably ``aws-waf-token``) between runs.

    A solved AWS WAF captcha sets a token cookie valid for roughly three
    days; persisting it lets subsequent runs skip the manual challenge.
    Cookie values are NEVER logged.  The file is written atomically so a
    crash mid-write cannot corrupt the stored state.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> list[dict] | None:
        """Return stored cookies, or None if missing/corrupt/expired."""

        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, list):
            return None
        for cookie in raw:
            if (
                isinstance(cookie, dict)
                and cookie.get("name") == "aws-waf-token"
                and float(cookie.get("expires", -1)) <= time.time()
            ):
                # Token expired; stale state is useless to the portal.
                return None
        return raw

    def save(self, cookies: list[dict]) -> None:
        """Persist only Ergon/WAF-domain cookies atomically."""

        kept = [
            cookie
            for cookie in cookies
            if any(
                marker in str(cookie.get("domain", ""))
                for marker in _WAF_COOKIE_DOMAIN_MARKERS
            )
        ]
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(kept), encoding="utf-8"
        )  # Values never logged anywhere.
        tmp.replace(self._path)


class ErgonClient:
    """Automates the Ergon portal with one authenticated browser per run."""

    def __init__(
        self,
        settings: Settings,
        browser_factory: BrowserOpener | None = None,
        *,
        headful: bool = False,
        waf_store: WafTokenStore | None = None,
    ) -> None:
        self._settings = settings
        if browser_factory is None:
            self._headful = headful
            browser_factory = lambda settings: _default_browser_factory(
                settings, headful=headful
            )
        else:
            # Injected factories manage their own launch options.
            self._headful = False
        self._browser_factory = browser_factory
        self._waf_store = waf_store

    # -- public API ------------------------------------------------------

    async def fetch_rolling(self) -> FetchResult:
        """Fetch the last three days of usage and return one payload."""

        return await self._fetch_usage(None)

    async def fetch_day(self, day: date) -> FetchResult:
        """Fetch usage for a single Brisbane day."""

        if not isinstance(day, date):
            raise TypeError("day must be a date.")
        return await self._fetch_usage(day)

    async def fetch_rates(self) -> tuple[TariffRate, ...]:
        """Fetch the tariff-metering page and parse its rate sections."""

        observed_at = datetime.now(timezone.utc)
        async with self._run("rates") as portal:
            url = TARIFF_URL_TEMPLATE.format(account=portal.account_id)
            page = await portal.context.new_page()
            try:
                logger.info("Rates: loading %s", url)
                response = await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=PAGE_LOAD_TIMEOUT_MS,
                )
                _check_portal_access(
                    page.url, "rates", response=response, html=await page.content(),
                    signed_in=True,
                )
                await _dismiss_better_offer(page)
                logger.info("Rates: page loaded; expanding tariff accordions...")
                # The live portal renders tariffs as collapsed accordions:
                # expand every heading naming a tariff before reading the DOM,
                # mirroring scripts/diagnose_rates_page.py.  Clicks are
                # best-effort; a failure leaves the section collapsed.
                try:
                    headings = await page.locator("h1, h2, h3").all()
                except Exception:
                    headings = []
                for heading in headings:
                    try:
                        text = ((await heading.text_content()) or "").strip()
                    except Exception:
                        continue
                    if "tariff" not in text.lower():
                        continue
                    await _dismiss_better_offer(page)
                    try:
                        await heading.click(timeout=PAGE_LOAD_TIMEOUT_MS)
                        await page.wait_for_timeout(CLICK_SETTLE_MS)
                    except Exception:
                        logger.debug("Tariff accordion click failed: %s", text[:40])
                html = await page.content()
                _check_portal_access(page.url, "rates", html=html, signed_in=True)
            finally:
                await page.close()
        rates = extract_tariff_rates(html, portal.account_id, observed_at)
        return tuple(rates)

    # -- internals --------------------------------------------------------

    def _usage_url(self, account_id: str, day: date | None) -> str:
        # Live-confirmed format: custom period with DD/MM/YYYY dates.  The
        # rolling fetch includes today and the previous completed days.
        if day is None:
            today = datetime.now(ZoneInfo("Australia/Brisbane")).date()
            start = today - timedelta(days=ROLLING_COMPLETED_DAYS)
            return USAGE_URL_TEMPLATE.format(account=account_id) + (
                f"?periodDays=custom&startDate={start.strftime('%d/%m/%Y')}"
                f"&endDate={today.strftime('%d/%m/%Y')}"
            )
        return USAGE_URL_TEMPLATE.format(account=account_id) + (
            f"?periodDays=custom&startDate={day.strftime('%d/%m/%Y')}"
            f"&endDate={day.strftime('%d/%m/%Y')}"
        )

    async def _fetch_usage(self, day: date | None) -> FetchResult:
        candidates: list[CapturedJson] = []
        stage = "history" if day is not None else "rolling"
        blocked_response = None

        async def _capture(response) -> None:
            nonlocal blocked_response
            if (
                _requires_verification(response)
                and urlsplit(response.url).hostname == urlsplit(PORTAL_BASE).hostname
            ):
                blocked_response = response
                return
            await _capture_response_into(response, candidates)

        async with self._run(stage) as portal:
            # Reuse the login tab (WAF trust is page-scoped in practice); a
            # second tab was observed to render without data.
            page = portal.page

            def check_access(*, response=None, html: str = "") -> None:
                _check_portal_access(
                    page.url, stage, response=blocked_response or response,
                    html=html, signed_in=True,
                )

            try:
                page.on("response", _capture)
                logger.info("Usage: loading usage page...")
                response = await page.goto(
                    self._usage_url(portal.account_id, day),
                    wait_until="domcontentloaded",
                    timeout=45_000,
                )
                check_access(response=response, html=await page.content())
                await _dismiss_better_offer(page)
                logger.info("Usage: page loaded; waiting for chart data...")
                # The usage page is a SPA: the data arrives via XHR after
                # load.  Wait until at least one JSON response has been
                # captured (bounded), then give rendering a moment before
                # taking the DOM snapshot for the fallback path.
                deadline = asyncio.get_running_loop().time() + USAGE_XHR_WAIT_MS / 1000
                while not candidates and blocked_response is None:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(0.25, remaining))
                check_access()
                await page.wait_for_timeout(1_000)
                check_access(html=await page.content())
                await _dismiss_better_offer(page)
                # The chart renders asynchronously after load; wait for bar
                # shapes before reading React props (bounded, best-effort —
                # a non-usage page simply times out).  45s: low-memory hosts
                # render the heavy SPA chart significantly slower.
                try:
                    await page.wait_for_selector(
                        ".recharts-bar-rectangle", timeout=45_000
                    )
                    await page.wait_for_timeout(1_000)
                except Exception:  # noqa: BLE001 - not a chart page
                    pass
                html = await page.content()
                check_access(html=html)
                # The live portal renders usage as a Recharts chart; hourly
                # rows live in the React props of each bar shape.  Read them
                # while the page is open (returns [] on any failure).  Also
                # capture the shape count so a failed read is self-describing.
                chart_rows = await _read_chart_payloads(page)
                check_access()
                if chart_rows:
                    logger.info("Chart payload read: %d rows.", len(chart_rows))
                else:
                    # The SPA sometimes skips rendering the chart on a
                    # same-URL client-side navigation.  A full reload forces
                    # a fresh server-side render; retry once.
                    logger.info("No chart rendered; reloading the page once...")
                    response = await page.reload(
                        wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS
                    )
                    check_access(response=response, html=await page.content())
                    await _dismiss_better_offer(page)
                    try:
                        await page.wait_for_selector(
                            ".recharts-bar-rectangle", timeout=CHART_RENDER_WAIT_MS
                        )
                        await page.wait_for_timeout(1_000)
                        chart_rows = await _read_chart_payloads(page)
                        if chart_rows:
                            logger.info(
                                "Chart payload read after reload: %d rows.",
                                len(chart_rows),
                            )
                    except Exception:  # noqa: BLE001 - not a chart page
                        pass
                    check_access(html=await page.content())
                try:
                    chart_shape_count = await page.evaluate(
                        "document.querySelectorAll('.recharts-bar-rectangle path,"
                        " .recharts-bar-rectangle rect').length"
                    )
                except Exception:  # noqa: BLE001
                    chart_shape_count = -1
                check_access()
                if not chart_rows:
                    # Zero shapes after reload: either a genuinely empty day
                    # (Ergon hasn't published data yet — a normal condition
                    # for recent days) or a render failure.  Both surface as
                    # an empty reading set; the coordinator treats an empty
                    # backfill day as complete rather than failed, and the
                    # rolling sync will pick data up when it appears.
                    logger.info(
                        "Usage page for %s rendered with no chart data "
                        "(likely an unpublished/empty day).",
                        day.isoformat() if day else "rolling window",
                    )
            finally:
                await page.close()
        return _resolve_readings(
            portal.account_id, candidates, html, chart_rows, chart_shape_count, day
        )

    def _run(self, stage: str):
        """Context manager performing login and account discovery."""

        return _AuthenticatedRun(
            self._settings,
            self._browser_factory,
            stage=stage,
            headful=self._headful,
            waf_store=self._waf_store,
        )



class _Portal:
    """Result of a successful login plus account discovery.

    ``page`` is the SAME tab the login happened in.  The live portal is a
    WAF-protected SPA; opening a second tab for the usage fetch gets a fresh
    (often blocked) render, so callers must reuse this page.
    """

    def __init__(self, context, account_id: str, page) -> None:
        self.context = context
        self.account_id = account_id
        self.page = page


class _AuthenticatedRun:
    """Async context manager: one browser, one context, login, discovery."""

    def __init__(
        self,
        settings: Settings,
        browser_factory: BrowserOpener,
        *,
        stage: str,
        headful: bool = False,
        waf_store: WafTokenStore | None = None,
    ) -> None:
        self._settings = settings
        self._browser_factory = browser_factory
        self._sign_in_stage = f"{stage}_sign_in"
        self._headful = headful
        self._waf_store = waf_store
        self._opener = None
        self._browser = None
        self._context = None

    async def __aenter__(self) -> _Portal:
        self._opener = self._browser_factory(self._settings)
        self._browser = await self._opener.__aenter__()
        try:
            # The portal's bot protection (Cloudflare/AWS WAF) rejects
            # Playwright's default "HeadlessChrome" user agent outright.
            # Present a normal Chrome UA on the same engine version.
            self._context = await self._browser.new_context(
                user_agent=REALISTIC_USER_AGENT,
                locale="en-AU",
                timezone_id="Australia/Brisbane",
                viewport={"width": 1280, "height": 800},
                screen={"width": 1280, "height": 800},
            )
            # Stealth is applied identically for headless and headful runs.
            await self._context.add_init_script(_STEALTH_JS)
            if self._waf_store is not None:
                cookies = self._waf_store.load()
                if cookies:
                    try:
                        await self._context.add_cookies(cookies)
                    except Exception:  # noqa: BLE001 - stale format must not crash
                        logger.warning("Could not restore WAF cookies; continuing fresh.")
            page = await self._context.new_page()
            try:
                await self._login(page)
                account_id = await self._discover_account(page)
                _check_portal_access(page.url, self._sign_in_stage, html=await page.content())
                await _dismiss_better_offer(page)
            except Exception:
                await page.close()
                raise
            # The login page stays OPEN; the usage fetch navigates this same
            # tab (matching the proven manual-probe flow).
            return _Portal(self._context, account_id, page)
        except Exception:
            await self._cleanup()
            raise

    async def __aexit__(self, *_exc) -> None:
        # Save cookies on reaching __aexit__ of a run: login + account
        # discovery succeeded inside __aenter__, so the WAF demonstrably let
        # us through, and the fresh token is worth persisting.  A run that
        # failed __aenter__ never reaches here (its __aexit__ is invoked on
        # the un-entered object is avoided because __aenter__ raised before
        # returning).  Best-effort; cleanup always proceeds.
        if self._waf_store is not None and self._context is not None:
            try:
                cookies = await self._context.cookies()
                self._waf_store.save(cookies)
            except Exception:  # noqa: BLE001 - persistence must not mask errors
                logger.warning("Could not persist WAF cookies.")
        await self._cleanup()

    async def _cleanup(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:  # noqa: BLE001 - cleanup must never mask errors
                logger.warning("Browser context close failed.")
            self._context = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:  # noqa: BLE001
                logger.warning("Browser close failed.")
            self._browser = None
        if self._opener is not None:
            try:
                await self._opener.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                logger.warning("Playwright shutdown failed.")
            self._opener = None

    async def _login(self, page) -> None:
        # Navigate to the portal; unauthenticated visitors are redirected to
        # the auth sign-in page (confirmed live: /portal ->
        # /auth/signin?callbackUrl=/portal).  With a restored session (WAF
        # store carries the auth session token too), the dashboard renders
        # immediately with no login form.
        response = await page.goto(PORTAL_BASE, wait_until="domcontentloaded")
        _check_portal_access(
            page.url, self._sign_in_stage, response=response, html=await page.content()
        )
        await _dismiss_better_offer(page)
        # Wait for EITHER state: already logged in (account link) or the
        # sign-in form.  Challenge pages show neither (only hidden WAF
        # inputs), so a generic "input" wait would mislead.
        await self._wait_for_sign_in_view(
            page,
            _LANDING_SIGN_IN_VIEW,
            "Ergon showed neither the sign-in form nor the account dashboard before sign-in.",
            checkpoint="before_submit",
            timeout=LOGIN_WAIT_MS,
        )
        _check_portal_access(page.url, self._sign_in_stage, html=await page.content())
        if await page.locator(_VISIBLE_ACCOUNT_LINK).count() > 0:
            # Session restored; no login needed.
            return
        email_selector = await _first_visible(page, EMAIL_SELECTORS)
        password_selector = await _first_visible(page, PASSWORD_SELECTORS)
        await page.fill(email_selector, self._settings.ergon_email)
        await page.fill(password_selector, self._settings.ergon_password)
        submit_selector = await _first_visible(page, SUBMIT_SELECTORS)
        await page.click(submit_selector)
        # Wait on the existing page for the dashboard or a visible access block.
        message = "Ergon did not show the account dashboard after the sign-in form was submitted."
        await self._wait_for_sign_in_view(
            page,
            _POST_SIGN_IN_VIEW,
            message,
            checkpoint="after_submit",
            timeout=POST_SIGN_IN_WAIT_MS,
        )
        html = await page.content()
        dashboard_found = await page.locator(_VISIBLE_ACCOUNT_LINK).count() > 0
        if not dashboard_found:
            _log_sign_in_page(self._sign_in_stage, "after_submit", page.url, html)
        _check_portal_access(page.url, self._sign_in_stage, html=html)
        if not dashboard_found:
            raise AuthenticationError(message)

    async def _wait_for_sign_in_view(
        self, page, selector: str, message: str, *, checkpoint: str, timeout: int
    ) -> None:
        for attempt in range(2):
            try:
                await page.wait_for_selector(
                    selector,
                    timeout=CHALLENGE_WAIT_MS if self._headful else timeout,
                )
                return
            except Exception as error:  # noqa: BLE001
                try:
                    html = await page.content()
                except Exception:  # noqa: BLE001 - the page may be navigating or closed
                    html = None
                _check_portal_access(page.url, self._sign_in_stage, html=html or "")
                # The offer can appear while the dashboard is still loading.
                if (
                    attempt == 0
                    and checkpoint == "before_submit"
                    and html is not None
                    and await _dismiss_better_offer(page)
                ):
                    continue
                _log_sign_in_page(self._sign_in_stage, checkpoint, page.url, html)
                logger.warning(
                    "Ergon sign-in view unavailable: stage=%s error_type=%s",
                    self._sign_in_stage,
                    type(error).__name__,
                )
                raise AuthenticationError(message) from None

    @staticmethod
    async def _discover_account(page) -> str:
        # The login wait has already confirmed an account link exists; this
        # collects the hrefs (including the SPA nav) and extracts the single
        # A-... account from them.
        links = await _page_hrefs(page)
        try:
            return discover_single_account(links)
        except AccountDiscoveryError:
            # Fall back to the URL itself (older flows embedded the account).
            try:
                return discover_single_account([str(page.url)])
            except AccountDiscoveryError:
                raise AccountDiscoveryError() from None


async def _page_hrefs(page) -> list[str]:
    """Best-effort href collection from the post-login page."""

    try:
        return await page.eval_on_selector_all(
            "a[href]", "elements => elements.map(e => e.href)"
        )
    except Exception:  # noqa: BLE001 - portal markup may differ
        return []


async def _capture_response_into(response, candidates: list[CapturedJson]) -> None:
    """Retain parsed JSON payloads in memory only; never log content."""

    try:
        url = response.url
        status = response.status
        content_type = response.headers.get("content-type", "")
    except Exception:  # noqa: BLE001 - detached responses are skipped
        return
    if "json" not in content_type.lower():
        return
    try:
        payload = await response.json()
    except Exception:  # noqa: BLE001 - non-JSON bodies are skipped
        return
    candidates.append(
        CapturedJson(url=url, status=status, content_type=content_type, payload=payload)
    )


async def _read_chart_payloads(page) -> list[dict]:
    """Best-effort read of wrapped Recharts bar-shape rows via React fibers.

    Uses the exact algorithm proven by the manual probe: walk each bar
    shape's React fiber/props for a ``payload`` prop, keeping the shape's
    ``series`` display name alongside it.  Each returned item is
    ``{"series": str | None, "payload": {hour row}}``; the series name is
    what ``extract_chart_payloads`` uses to map RTC codes to display tariff
    names.  Retries briefly; returns [] only when no rows appear within the
    bounded window.
    """

    attempts = 10
    for attempt in range(attempts):
        try:
            wrapped = await page.evaluate(_RECHARTS_PAYLOAD_JS)
        except Exception:  # noqa: BLE001 - portal markup may differ
            return []
        if isinstance(wrapped, list) and wrapped:
            rows: list[dict] = []
            for item in wrapped:
                if not isinstance(item, dict):
                    continue
                payload = item.get("payload")
                if isinstance(payload, dict):
                    series = item.get("series")
                    data_key = item.get("dataKey")
                    rows.append(
                        {
                            "series": series if isinstance(series, str) else None,
                            "dataKey": data_key
                            if isinstance(data_key, str)
                            else None,
                            "payload": payload,
                        }
                    )
            if rows:
                return rows
        if attempt < attempts - 1:
            await page.wait_for_timeout(1_000)
    return []


def _resolve_readings(
    account_id: str,
    candidates: list[CapturedJson],
    html: str,
    chart_rows: list[dict],
    chart_shape_count: int,
    day: date | None,
) -> FetchResult:
    """Prefer structured payload, then Recharts rows, then DOM extraction.

    A chart page that rendered but held no rows for the requested day is an
    EMPTY DAY (Ergon has not published data yet), not a failure: it returns
    an empty reading set with source ``"chart"`` so the coordinator can
    checkpoint the day and pick data up on a later sync.
    """

    try:
        readings = select_usage_payload(candidates, account_id, day)
        source: Literal["structured", "chart", "dom"] = "structured"
    except ExtractionError:
        try:
            readings = extract_chart_payloads(chart_rows, account_id, day)
            source = "chart"
        except ExtractionError:
            # An empty/unpublished day on an otherwise healthy page (the
            # caller logged the page state).  Only applies to a specific
            # requested day: the rolling window still falls back to DOM.
            # Return empty rather than raising so backfill days checkpoint
            # normally and the batch continues.
            if day is not None and chart_shape_count == 0:
                return FetchResult(account_id=account_id, readings=(), source="chart")
            try:
                readings = extract_dom(html, account_id, day)
                source = "dom"
            except ExtractionError as dom_error:
                raise ExtractionError(
                    f"{dom_error.safe_message} (chart shapes on page: {chart_shape_count})"
                ) from None
    return FetchResult(account_id=account_id, readings=tuple(readings), source=source)


# Interactive verification: poll interval for the challenge/signin monitor,
# and the hard timeout after which the session stops itself.
VERIFY_POLL_SECONDS = 2.0
VERIFY_TIMEOUT_SECONDS = 600
_INSPECTION_NAVIGATION_ERRORS = (
    "Unable to retrieve content because the page is navigating and changing the content",
    "Execution context was destroyed, most likely because of a navigation",
)
CLICK_SETTLE_MS = 500



class VerificationSession:
    """A browser held open on the WAF challenge for interactive solving.

    Launched on demand from the status UI. Streams screenshots and forwards
    clicks so the operator can solve the challenge through the ingress UI.
    Detects success by the account link appearing, then saves WAF cookies.
    """

    def __init__(
        self,
        settings: Settings,
        waf_store: WafTokenStore | None,
        browser_factory: BrowserOpener | None = None,
    ) -> None:
        self._settings = settings
        self._waf_store = waf_store
        self._browser_factory = browser_factory
        self._opener = None
        self._browser = None
        self._context = None
        self.page = None
        self._status = "idle"
        self._error_message: str | None = None
        self._last_access_signal: str | None = None
        self._saw_account_link = False
        self._closed = False
        self._monitor_task: asyncio.Task | None = None

    # -- state ------------------------------------------------------------

    @property
    def status(self) -> str:
        return self._status

    @property
    def error_message(self) -> str | None:
        # Only ever set from fixed safe strings; never include exception text.
        return self._error_message

    @property
    def closed(self) -> bool:
        return self._closed

    def _set_error(self, message: str) -> None:
        self._status = "error"
        self._error_message = message

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        """Idempotently launch the browser and classify the landing page."""

        if self._status != "idle" or self._closed:
            return
        try:
            self._opener = (
                self._browser_factory(self._settings)
                if self._browser_factory is not None
                else _default_browser_factory(self._settings, headful=False)
            )
            self._browser = await self._opener.__aenter__()
            self._context = await self._browser.new_context(
                user_agent=REALISTIC_USER_AGENT,
                locale="en-AU",
                timezone_id="Australia/Brisbane",
                viewport={"width": 1280, "height": 800},
                screen={"width": 1280, "height": 800},
            )
            await self._context.add_init_script(_STEALTH_JS)
            if self._waf_store is not None:
                cookies = self._waf_store.load()
                if cookies:
                    try:
                        await self._context.add_cookies(cookies)
                    except Exception:  # noqa: BLE001
                        logger.warning("Could not restore WAF cookies; continuing fresh.")
            self.page = await self._context.new_page()
            try:
                response = await self.page.goto(PORTAL_BASE, wait_until="domcontentloaded")
            except Exception:  # noqa: BLE001 - navigation failure is a safe status
                self._set_error("Portal could not be reached. Try again.")
                await self._teardown()
                return
            await self._classify(response)
            if self._status in ("idle", "challenge", "signin"):
                self._monitor_task = asyncio.create_task(self._monitor())
        except Exception:  # noqa: BLE001 - never raise to the caller
            logger.warning("Verification session launch failed.", exc_info=True)
            self._set_error("Could not start the verification browser. Try again.")
            await self._teardown()

    async def _classify(self, response=None) -> None:
        """Inspect the page and set status; poll helper for the monitor."""

        if self.page is None or self._closed or self._status in ("done", "error"):
            return
        try:
            block = _portal_access_block(
                self.page.url, response=response, html=await self.page.content()
            )
            if block is not None:
                signal, message = block
                if signal != self._last_access_signal:
                    _log_portal_block("interactive_verification", signal, response)
                    self._last_access_signal = signal
                if signal == "account_locked":
                    self._set_error(message)
                    return
            if await self.page.locator(_ACCOUNT_LINK).count() > 0:
                self._saw_account_link = True
                await self._finish_success()
                return
            # Only a VISIBLE login field means "signin": challenge pages
            # embed hidden inputs (WAF token fields) that would otherwise
            # be misclassified.
            login_selector = ", ".join(EMAIL_SELECTORS)
            if await self.page.locator(login_selector).count() > 0:
                self._status = "signin"
                self._last_access_signal = None
            else:
                self._status = "challenge"
        except Exception as error:  # noqa: BLE001
            if self._closed or self._status in ("done", "error"):
                return
            if any(message in str(error) for message in _INSPECTION_NAVIGATION_ERRORS):
                # Keep the current viewer state and inspect again on the next poll.
                if self._status == "idle":
                    self._status = "challenge"
                logger.debug("Portal inspection deferred while the page navigates.")
                return
            logger.warning(
                "Portal inspection failed: stage=interactive_verification error_type=%s",
                type(error).__name__,
            )
            self._set_error("Could not inspect the portal page. Try again.")

    async def _finish_success(self) -> None:
        self._status = "done"
        self._error_message = None
        if self._waf_store is not None and self._context is not None:
            try:
                cookies = await self._context.cookies()
                self._waf_store.save(cookies)
            except Exception:  # noqa: BLE001
                logger.warning("Could not persist WAF cookies.")

    async def _monitor(self) -> None:
        """Poll page state every second until done/closed/error/timeout."""

        deadline = asyncio.get_running_loop().time() + VERIFY_TIMEOUT_SECONDS
        while not self._closed and self._status not in ("done", "error"):
            if asyncio.get_running_loop().time() >= deadline:
                self._set_error("Verification timed out. Start again.")
                await self.close()
                return
            await self._wait_page(VERIFY_POLL_SECONDS)
        if self._status == "done":
            await self.close()

    async def _wait_page(self, seconds: float) -> None:
        """Sleep then re-classify (page-state transition poll)."""

        await asyncio.sleep(seconds)
        if not self._closed:
            await self._classify()

    # -- operator surface ---------------------------------------------------

    async def screenshot(self) -> bytes | None:
        if self.page is None or self._closed:
            return None
        try:
            return await self.page.screenshot(type="png")
        except Exception:  # noqa: BLE001
            return None

    async def click(self, x: int, y: int) -> None:
        if self.page is None or self._closed or self._status == "error":
            return
        try:
            await self.page.mouse.click(x, y)
            await self.page.wait_for_timeout(CLICK_SETTLE_MS)
        except Exception:  # noqa: BLE001
            return
        await self._classify()

    async def reload(self) -> None:
        """Reload the challenge page — the owner's known bot-detection fix."""

        if self.page is None or self._closed or self._status == "error":
            return
        try:
            response = await self.page.reload(wait_until="domcontentloaded")
            await self.page.wait_for_timeout(CLICK_SETTLE_MS)
        except Exception:  # noqa: BLE001
            return
        await self._classify(response)

    async def click_begin(self) -> bool:
        """Click the AWS challenge's Begin button if present.

        The challenge renders a two-stage flow (Begin, then an image grid);
        pressing Begin up front saves the operator a click.  Returns True
        when the button was found and pressed.
        """

        if self.page is None or self._closed or self._status == "error":
            return False
        try:
            begin = self.page.locator("#amzn-captcha-verify-button")
            if await begin.count() == 0:
                return False
            await begin.click(timeout=5_000)
            await self.page.wait_for_timeout(CLICK_SETTLE_MS)
        except Exception:  # noqa: BLE001
            return False
        await self._classify()
        return True

    async def fill_login(self, email: str, password: str) -> None:
        """Fill and submit the sign-in form (same selectors as _login).

        Reserved for a future operator surface (credential entry is not
        exposed in the viewer UI today).
        """

        if self._status != "signin" or self.page is None or self._closed:
            return
        try:
            email_selector = await _first_visible(self.page, EMAIL_SELECTORS)
            password_selector = await _first_visible(self.page, PASSWORD_SELECTORS)
            await self.page.fill(email_selector, email)
            await self.page.fill(password_selector, password)
            submit_selector = await _first_visible(self.page, SUBMIT_SELECTORS)
            await self.page.click(submit_selector)
        except Exception:  # noqa: BLE001 - never leak selector/exception detail
            self._set_error("Could not submit the sign-in form. Try again.")
            return
        self._status = "challenge"  # sign-in submitted; watch for the dashboard

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Persist only when the portal was demonstrably reached.
        if self._saw_account_link and self._waf_store is not None and self._context is not None:
            try:
                cookies = await self._context.cookies()
                self._waf_store.save(cookies)
            except Exception:  # noqa: BLE001
                logger.warning("Could not persist WAF cookies.")
        await self._teardown()

    async def _teardown(self) -> None:
        # If the monitor task itself initiated teardown (timeout or done
        # transition), cancelling the currently running task would raise
        # CancelledError at the next await and skip the browser cleanup below.
        current_task = asyncio.current_task()
        if self._monitor_task is not None and self._monitor_task is not current_task:
            self._monitor_task.cancel()
        self._monitor_task = None
        self.page = None
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:  # noqa: BLE001
                pass
            self._context = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:  # noqa: BLE001
                pass
            self._browser = None
        if self._opener is not None:
            try:
                await self._opener.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._opener = None


class VerificationManager:
    """Owns the single interactive verification session."""

    def __init__(
        self,
        settings: Settings,
        waf_store: WafTokenStore | None,
        browser_factory: BrowserOpener | None = None,
    ) -> None:
        self._settings = settings
        self._waf_store = waf_store
        self._browser_factory = browser_factory
        self._session: VerificationSession | None = None
        self._lock = asyncio.Lock()

    def _state(self, active: bool) -> dict:
        session = self._session
        return {
            "active": active,
            "status": session.status if session else "idle",
            "error": session.error_message if session else None,
        }

    async def start(self) -> dict:
        """Start (or reuse) the single live verification session.

        Serialized by a lock so overlapping requests cannot both construct
        sessions; an already-active session is reused rather than restarted.
        """
        async with self._lock:
            if (
                self._session is not None
                and not self._session.closed
                and self._session.status not in ("error", "idle")
            ):
                return self._state(True)
            # A stale (closed/errored) session is discarded before starting.
            if self._session is not None:
                await self._session.close()
            self._session = VerificationSession(
                self._settings, self._waf_store, browser_factory=self._browser_factory
            )
            await self._session.start()
            return self._state(self._session.status not in ("error", "idle"))

    async def status(self) -> dict:
        session = self._session
        if session is None or session.closed:
            return {"active": False, "status": session.status if session else "idle", "error": session.error_message if session else None}
        return self._state(True)

    async def screenshot(self) -> bytes | None:
        if self._session is None or self._session.closed:
            return None
        return await self._session.screenshot()

    async def click(self, x: int, y: int) -> dict:
        if self._session is None or self._session.closed:
            return {"clicked": False}
        await self._session.click(x, y)
        return {"clicked": True}

    async def reload(self) -> dict:
        if self._session is None or self._session.closed:
            return {"reloaded": False}
        await self._session.reload()
        return {"reloaded": True}

    async def click_begin(self) -> dict:
        if self._session is None or self._session.closed:
            return {"clicked": False}
        pressed = await self._session.click_begin()
        return {"clicked": pressed}

    async def fill_login(self, email: str, password: str) -> dict:
        if self._session is None or self._session.closed:
            return {"submitted": False}
        await self._session.fill_login(email, password)
        return {"submitted": True}

    async def stop(self) -> dict:
        async with self._lock:
            if self._session is not None:
                await self._session.close()
            return {"stopped": True}


def _default_browser_factory(settings: Settings, headful: bool = False):
    """Launch Chromium; playwright is imported lazily here."""

    from playwright.async_api import async_playwright  # noqa: PLC0415

    class _Opener:
        async def __aenter__(self):
            self._pw = await async_playwright().start()
            return await self._pw.chromium.launch(
                headless=not headful, args=list(_LAUNCH_ARGS)
            )

        async def __aexit__(self, *_exc) -> None:
            await self._pw.stop()

    return _Opener()
