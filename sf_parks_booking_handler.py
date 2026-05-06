"""
SF Parks Booking Handler
Walks the SF Rec & Park field booking flow from login through checkout,
optionally submitting payment.

Persistent browser profile keeps reCAPTCHA v3 fingerprint warm across runs.

Usage:
  uv run python sf_parks_booking_handler.py            # debug (no payment)
  uv run python sf_parks_booking_handler.py --live     # submit payment
  uv run python sf_parks_booking_handler.py --reset_balance  # reset Drew's balance to $0
"""
import argparse
import asyncio
import json
import logging
import os
import random
import textwrap
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv
from playwright.async_api import BrowserContext, Locator, Page, async_playwright

load_dotenv()

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("playwright").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# ── SES email notifications ─────────────────────────────────────────────────
SES_FROM = "servers@moderation.co"
SES_TO = "duesty@gmail.com"
SES_CC_LIVE = "drewlindsey@gmail.com"  # CC on all live (non-debug) emails
SES_REGION = os.getenv("AWS_SES_REGION", "us-west-1")

_ses_client = None


def _get_ses() -> "boto3.client":
    global _ses_client
    if _ses_client is None:
        _ses_client = boto3.client(
            "ses",
            region_name=SES_REGION,
            aws_access_key_id=os.environ["AWS_SES_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["AWS_SES_SECRET_ACCESS_KEY"],
        )
    return _ses_client


def notify(subject: str, body: str, debug_mode: bool = True) -> None:
    """
    Send a plain-text email via SES.
    In live mode Drew is added as a recipient. Logs a warning on failure (never raises).
    """
    to_addresses = [SES_TO]
    if not debug_mode:
        to_addresses.append(SES_CC_LIVE)
    try:
        _get_ses().send_email(
            Source=SES_FROM,
            Destination={"ToAddresses": to_addresses},
            Message={
                "Subject": {"Data": subject, "Charset": "UTF-8"},
                "Body": {"Text": {"Data": body, "Charset": "UTF-8"}},
            },
        )
        log.info("Notification sent: %s → %s", subject, to_addresses)
    except (BotoCoreError, ClientError) as exc:
        log.warning("SES notification failed (non-fatal): %s", exc)


# ── Balance tracker ────────────────────────────────────────────────────────────
# balance.json schema:
#   last_payment_date : "YYYY-MM-DD"  — the Wednesday Drew last settled up with Matt
#                                       (set this manually when Drew pays; also set at
#                                        season start so the count begins correctly)
#   skipped_weeks     : int (optional, default 0) — Wednesdays in the period where
#                       no booking was made (e.g. field closed, nobody showed up)
#
# Balance = (Wednesdays strictly after last_payment_date up to today) - skipped_weeks
# multiplied by WEEKLY_AMOUNT.  The booking script never writes to this file —
# it is only updated manually when Drew pays Matt back (use --reset_balance).
BALANCE_FILE = Path("./balance.json")
WEEKLY_AMOUNT = 60.74


def _load_balance_data() -> dict:
    if BALANCE_FILE.exists():
        try:
            with open(BALANCE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {"last_payment_date": None, "skipped_weeks": 0}


def _save_balance_data(data: dict) -> None:
    with open(BALANCE_FILE, "w") as f:
        json.dump(data, f, indent=2)


def _count_wednesdays_since(date_str: str | None) -> int:
    """Count Wednesdays strictly after date_str up to and including today."""
    if not date_str:
        return 0
    from datetime import date as _date
    start = datetime.strptime(date_str, "%Y-%m-%d").date()
    today = datetime.now().date()
    if today <= start:
        return 0
    # Jump to the first Wednesday strictly after start
    days_ahead = (2 - start.weekday()) % 7  # Wednesday == weekday 2
    if days_ahead == 0:
        days_ahead = 7  # start itself is Wednesday — skip to the next one
    first_wed = start + timedelta(days=days_ahead)
    if first_wed > today:
        return 0
    return (today - first_wed).days // 7 + 1


def get_balance_weeks() -> int:
    """Billable weeks (bookings) since Drew last paid Matt."""
    data = _load_balance_data()
    weeks = _count_wednesdays_since(data.get("last_payment_date"))
    skipped = int(data.get("skipped_weeks", 0))
    return max(0, weeks - skipped)


def get_balance() -> float:
    """Dollar amount Drew owes Matt."""
    return round(get_balance_weeks() * WEEKLY_AMOUNT, 2)


def reset_balance() -> None:
    """Set last_payment_date to today (Drew just paid Matt back)."""
    data = _load_balance_data()
    data["last_payment_date"] = datetime.now().strftime("%Y-%m-%d")
    data["skipped_weeks"] = 0
    _save_balance_data(data)
    log.info("Balance reset — last_payment_date set to today, skipped_weeks cleared.")


# ── Constants ──────────────────────────────────────────────────────────────────
MAX_ATTEMPTS = 10

BASE_URL = "https://anc.apm.activecommunities.com/sfrecpark"
SIGNIN_URL = f"{BASE_URL}/signin"
# groupId=28 → soccer / half-pitch field reservations
RESERVATION_URL = (
    f"{BASE_URL}/reservation/landing/quick"
    "?groupId=28&fromLoginPage=true&from_original_cui=true"
)

PROFILE_DIR = Path("./playwright_profile")
DEBUG_DIR = Path("./debug")
LOGS_DIR = Path("./logs")

# Facilities to consider, checked in priority order
TARGET_PARKS = ["BEACH", "MINNIE"]
# Both consecutive slots are required
TARGET_SLOTS = ["8:00 PM - 9:00 PM", "9:00 PM - 10:00 PM"]


# ── Handler ────────────────────────────────────────────────────────────────────
class SFParksBookingHandler:
    def __init__(self, debug_mode: bool = True, pause_on_load: bool = False) -> None:
        self.login_email: str = os.environ["SF_PARKS_LOGIN"]
        self.password: str = os.environ["SF_PARKS_PASSWORD"]
        self.cvv: str = os.environ["SF_PARKS_CREDIT_CARD_CVV"]
        self.debug_mode: bool = debug_mode
        self.pause_on_load: bool = pause_on_load
        PROFILE_DIR.mkdir(exist_ok=True)
        DEBUG_DIR.mkdir(exist_ok=True)
        LOGS_DIR.mkdir(exist_ok=True)

    # ── Public entry-point ─────────────────────────────────────────────────────
    async def run(self, attempt: int = 1, max_attempts: int = MAX_ATTEMPTS) -> None:
        target_date = datetime.now() + timedelta(weeks=2)
        target_date_str = target_date.strftime("%m/%d/%Y")
        run_start = time.time()
        log.info("Booking handler started. Target date: %s", target_date_str)

        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                str(PROFILE_DIR),
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
                viewport={"width": 390, "height": 844},
                no_viewport=False,
            )
            page: Page = context.pages[0] if context.pages else await context.new_page()

            try:
                await self._ensure_logged_in(page)

                await self._navigate_to_reservation(page)
                await self._handle_preflight_modal(page)
                await self._set_date(page, target_date)
                await self._fill_event_name(page, target_date)
                pitch_name = await self._find_and_select_pitch(page)
                await self._click_confirm(page)
                await self._fill_custom_questions(page)
                await self._complete_reservation(page, target_date)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                checkout_path = DEBUG_DIR / f"checkout_{ts}.png"
                await page.screenshot(path=str(checkout_path), full_page=True)
                log.info("Checkout screenshot saved: %s", checkout_path)
                if self.debug_mode:
                    log.info(
                        "Booking flow complete for '%s'. "
                        "[DEBUG] Stopping at checkout — Pay not clicked.",
                        pitch_name,
                    )
                else:
                    log.info(
                        "Booking flow complete for '%s'. Payment submitted.",
                        pitch_name,
                    )

                elapsed = time.time() - run_start
                log.info("Booking succeeded on attempt %d (%.1fs).", attempt, elapsed)

                # Send notification before the hold so the email goes out
                # immediately while the browser is still open.
                notify(
                    subject="[Moderation] SF Parks Booking — SUCCESS",
                    body=textwrap.dedent(f"""\
                        SF Parks booking completed successfully.

                        Field   : {pitch_name}
                        Date    : {target_date_str}
                        Time    : 8:00 PM - 9:00 PM

                        Mode              : {"Debug (no payment)" if self.debug_mode else "Live (payment submitted)"}
                        Time of Completion: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                        Duration          : {elapsed:.1f}s
                        Attempt           : {attempt} / {max_attempts}
                        {_balance_line(self.debug_mode)}"""),
                    debug_mode=self.debug_mode,
                )

                HOLD_SECONDS = 120
                log.info(
                    "Browser will stay open for %ds — complete or cancel checkout "
                    "manually, then it will close automatically.",
                    HOLD_SECONDS,
                )
                hold_deadline = time.time() + HOLD_SECONDS
                while True:
                    remaining = int(hold_deadline - time.time())
                    if remaining <= 0:
                        log.info("Hold period elapsed — closing browser.")
                        break
                    try:
                        _ = page.url
                    except Exception:
                        log.info("Browser closed by user — exiting hold early.")
                        break
                    log.info("  Closing in %ds …", remaining)
                    await asyncio.sleep(min(10, remaining))
            except Exception as exc:
                await self._debug_screenshot(page, "fatal_error")
                log.error("Booking failed: %s", exc)
                raise
            finally:
                await context.close()
                log.info("Browser context closed; profile state saved.")

    # ── Step 1: Login ──────────────────────────────────────────────────────────
    async def _ensure_logged_in(self, page: Page) -> None:
        log.info("Checking authentication status …")
        await page.goto(SIGNIN_URL, wait_until="domcontentloaded")
        await self._pause(100, 300)

        if "signin" not in page.url:
            log.info("Already authenticated — skipping login.")
            return

        if self.pause_on_load:
            PAUSE_SECONDS = 20
            log.info("⏸  --pause_on_load: starting in %ds — start your recording now!", PAUSE_SECONDS)
            for remaining in range(PAUSE_SECONDS, 0, -5):
                log.info("  Starting in %ds …", remaining)
                await asyncio.sleep(5)
            log.info("▶  Resuming automation.")

        await self._do_login(page)

    async def _do_login(self, page: Page) -> None:
        log.info("Logging in as %s …", self.login_email)

        email_sel = page.locator(
            'input[aria-label*="Email address" i], '
            'input[placeholder*="Email address" i], '
            'input[aria-errormessage="signin_login_errorMsg"]'
        ).first
        await email_sel.wait_for(state="visible", timeout=12_000)
        await self._move_and_click(page, email_sel)
        await self._pause(80, 180)
        await email_sel.fill(self.login_email)

        await self._pause(150, 350)

        pw_sel = page.locator('input[type="password"]').first
        await pw_sel.wait_for(state="visible", timeout=5_000)
        await self._move_and_click(page, pw_sel)
        await self._pause(80, 180)
        await pw_sel.fill(self.password)

        await self._pause(200, 500)

        submit_sel = page.locator(
            'button[type="submit"], button:has-text("Sign in")'
        ).first
        await self._move_and_click(page, submit_sel)

        try:
            await page.wait_for_url(
                lambda url: "signin" not in url, timeout=20_000
            )
        except Exception:
            await self._debug_screenshot(page, "login_timeout")
            raise RuntimeError(
                "Login did not complete within 20 s. "
                "reCAPTCHA challenge or bad credentials? Check debug screenshot."
            )

        log.info("Logged in successfully. Current URL: %s", page.url)

    # ── Step 2: Navigate to reservation page ───────────────────────────────────
    async def _navigate_to_reservation(self, page: Page) -> None:
        log.info("Navigating to quick reservation page …")
        await page.goto(RESERVATION_URL, wait_until="domcontentloaded")
        await self._pause(200, 400)

        if "reservation" not in page.url:
            await self._debug_screenshot(page, "nav_failed")
            raise RuntimeError(
                f"Unexpected redirect after navigation. Landed on: {page.url}"
            )

        log.info("On reservation page: %s", page.url)

    # ── Step 2b: Handle any modal that fires on first load ─────────────────────
    async def _handle_preflight_modal(self, page: Page) -> None:
        try:
            modal = page.locator(".modal.is-open, .quick-need-to-answer").first
            await modal.wait_for(state="visible", timeout=4_000)
            log.info("Pre-flight modal detected — handling it now.")
            await self._fill_modal_questions(page, modal)
        except Exception:
            log.info("No pre-flight modal; continuing.")

    # ── Step 3: Set the reservation date ──────────────────────────────────────
    async def _set_date(self, page: Page, target_date: datetime) -> None:
        formatted = target_date.strftime("%m/%d/%Y")
        log.info("Setting reservation date to %s …", formatted)

        date_input = page.locator(
            'input[type="date"], '
            'input[placeholder*="date" i], '
            'input[aria-label*="date" i]'
        ).first

        try:
            await date_input.wait_for(state="visible", timeout=6_000)
            await self._move_and_click(page, date_input)
            await self._pause(80, 180)
            await date_input.fill(target_date.strftime("%Y-%m-%d"))
            await page.keyboard.press("Tab")
            log.info("Date set via native input.")
        except Exception:
            log.warning("Native date input not found; trying text-based date field.")
            alt_input = page.locator(
                '[class*="date" i] input, '
                '[data-testid*="date" i], '
                'input[class*="date" i]'
            ).first
            await alt_input.wait_for(state="visible", timeout=6_000)
            await self._move_and_click(page, alt_input)
            await self._pause(80, 180)
            await alt_input.triple_click()
            await alt_input.type(formatted, delay=50)
            await page.keyboard.press("Enter")
            log.info("Date set via text input fallback.")

        # Page needs a moment to reload pitch availability after date change
        await self._pause(400, 800)
        log.info("Date confirmed: %s", formatted)

    # ── Step 4: Find and select the right pitch + time slots ──────────────────
    async def _find_and_select_pitch(self, page: Page) -> str:
        log.info(
            "Waiting for grid to render, then scanning for first %s pitch …",
            "/".join(TARGET_PARKS),
        )

        await page.locator("div.scroller-0.grid-scroller").wait_for(
            state="attached", timeout=15_000
        )
        await self._pause(500, 1_000)

        scroller_count: int = await page.evaluate(
            "() => document.querySelectorAll('div.grid-scroller').length"
        )
        banner_pitches: list = await page.evaluate(
            """() => Array.from(
                document.querySelectorAll('div.grid-scroller')
            ).filter(row => row.querySelector('.unavailable-resource') &&
                            !row.querySelector('[role="gridcell"]'))
             .map(row => {
                 const t = row.querySelector('[aria-label]');
                 return t ? t.getAttribute('aria-label') : '(unknown)';
             })"""
        )
        log.info(
            "Scroller rows in DOM: %d  |  fully-blocked (banner, no gridcells): %d → %s",
            scroller_count, len(banner_pitches), banner_pitches,
        )

        cell_labels: list = await page.evaluate(
            """() => Array.from(
                document.querySelectorAll('[role="gridcell"]')
            ).map(e => (e.getAttribute('aria-label') || '').trim())
             .filter(Boolean)"""
        )
        log.info("Total grid cells in DOM (%d): %s", len(cell_labels), cell_labels)

        for park in TARGET_PARKS:
            cells_8pm = page.locator(
                f'[role="gridcell"][aria-label*="{park}"]'
                f'[aria-label*="8:00 PM - 9:00 PM"][aria-label*="Available"]'
            )
            count_8pm = await cells_8pm.count()
            log.info("  %s — available 8 PM cells: %d", park, count_8pm)

            for i in range(count_8pm):
                cell_8pm = cells_8pm.nth(i)
                aria = (await cell_8pm.get_attribute("aria-label")) or ""

                pitch_name = aria.replace("8:00 PM - 9:00 PM Available", "").strip()
                log.info("  Checking pitch: '%s'", pitch_name)

                cell_9pm = page.locator(
                    f'[role="gridcell"]'
                    f'[aria-label="{pitch_name} 9:00 PM - 10:00 PM Available"]'
                )
                if await cell_9pm.count() == 0:
                    log.info("  → no available 9 PM slot (back-to-back required), skipping.")
                    continue

                log.info("  [MATCH] %s — back-to-back available; booking 8 PM only.", pitch_name)

                await cell_8pm.scroll_into_view_if_needed()
                await self._pause(100, 200)
                await self._move_and_click(page, cell_8pm)
                log.info("  Selected: 8:00 PM - 9:00 PM")
                await self._pause(100, 250)

                return pitch_name

        await self._debug_screenshot(page, "no_pitch_found")
        raise RuntimeError(
            f"No {'/'.join(TARGET_PARKS)} pitch found with both "
            f"{TARGET_SLOTS[0]} and {TARGET_SLOTS[1]} available."
        )

    # ── Step 2b: Confirm "Reserve for myself" ─────────────────────────────────
    async def _confirm_reserve_for_myself(self, page: Page) -> None:
        log.info("Handling 'Reserve for myself' selector …")
        rfm_btn = page.locator(
            'button.filter-common__tag, button:has-text("Reserve for myself")'
        ).first
        try:
            await rfm_btn.wait_for(state="visible", timeout=8_000)
        except Exception:
            log.info("  'Reserve for myself' button not visible — skipping.")
            return

        await self._move_and_click(page, rfm_btn)
        log.info("  Opened 'Reserve for' panel.")
        await self._pause(200, 400)

        apply_btn = page.locator('button:has-text("Apply")').first
        try:
            await apply_btn.wait_for(state="visible", timeout=6_000)
            await self._move_and_click(page, apply_btn)
            log.info("  Clicked Apply — 'Reserve for myself' confirmed.")
        except Exception:
            log.info("  Apply button not found; panel may have auto-dismissed.")
        await self._pause(150, 350)

    # ── Step 5: Click Confirm in the booking footer ────────────────────────────
    async def _click_confirm(self, page: Page) -> None:
        log.info("Clicking Confirm to proceed to custom questions …")
        confirm_btn = page.locator(
            '[data-qa-id="quick-reservation-ok-button"], '
            'button[aria-label*="Confirm"]'
        ).first
        await confirm_btn.wait_for(state="visible", timeout=10_000)
        await self._move_and_click(page, confirm_btn)
        await self._pause(200, 500)

    # ── Step 5b: Fill event name on main page ─────────────────────────────────
    async def _fill_event_name(self, page: Page, target_date: datetime) -> None:
        event_date = target_date.strftime("%-m/%-d")
        event_name = f"NT Pickup Soccer - {event_date}"

        event_input = page.locator(
            '[data-qa-id="quick-reservation-eventType-name"], '
            'input[aria-label="Event name"]'
        ).first
        try:
            await event_input.wait_for(state="visible", timeout=6_000)
            await self._move_and_click(page, event_input)
            await self._pause(80, 180)
            await event_input.triple_click()
            await event_input.fill(event_name)
            log.info("Event name filled: '%s'", event_name)
        except Exception:
            log.info("Event name field not found on main page — will try later.")

    # ── Step 6: Fill custom questions modal ───────────────────────────────────
    async def _fill_custom_questions(self, page: Page) -> None:
        log.info("Waiting for Custom Questions modal …")
        modal = page.locator(".modal.is-open, .quick-need-to-answer").first
        try:
            await modal.wait_for(state="visible", timeout=15_000)
        except Exception:
            await self._debug_screenshot(page, "no_modal")
            raise RuntimeError(
                "Custom Questions modal did not appear within 15 s."
            )

        log.info("Custom Questions modal visible.")
        await self._pause(200, 400)
        await self._fill_modal_questions(page, modal)

    async def _fill_modal_questions(self, page: Page, modal: Locator) -> None:
        combos = modal.locator('[role="combobox"]')
        total = await combos.count()
        log.info("Found %d combobox(es) in modal.", total)

        for i in range(total):
            combo = combos.nth(i)
            await self._move_and_click(page, combo)
            await self._pause(100, 200)

            option_title = "Soccer" if i == 0 else "Yes"
            option = combo.locator(
                f'[role="option"][title="{option_title}"]'
            ).first
            await option.wait_for(state="visible", timeout=5_000)
            await self._move_and_click(page, option)
            log.info("  Q%d → %s", i + 1, option_title)
            await self._pause(80, 180)

        # ToS checkbox
        tos = modal.locator('input[type="checkbox"]').first
        if await tos.count() > 0:
            if not await tos.is_checked():
                await self._move_and_click(page, tos)
                log.info("  Checked Terms & Conditions.")
            else:
                log.info("  Terms & Conditions already checked.")

        await self._pause(150, 350)

        save_btn = modal.locator(
            'button.btn-strong:has-text("Save"), '
            'button:has-text("Save")'
        ).first
        await save_btn.wait_for(state="visible", timeout=8_000)
        await self._move_and_click(page, save_btn)
        log.info("Clicked Save — custom questions submitted.")
        await self._pause(300, 600)

    # ── Step 7: Reserve → Waiver → CVV → Checkout ────────────────────────────
    async def _complete_reservation(self, page: Page, target_date: datetime) -> None:
        await self._pause(300, 600)

        # ── 7a: Re-fill event name if still visible ───────────────────────────
        event_date = target_date.strftime("%-m/%-d")
        event_name = f"NT Pickup Soccer - {event_date}"
        event_input = page.locator(
            '[data-qa-id="quick-reservation-eventType-name"], '
            'input[aria-label="Event name"]'
        ).first
        try:
            await event_input.wait_for(state="visible", timeout=3_000)
            current = await event_input.input_value()
            if not current:
                await event_input.fill(event_name)
                log.info("Re-filled event name: '%s'", event_name)
        except Exception:
            pass

        # ── 7b: Click the Reserve button ──────────────────────────────────────
        reserve_btn = page.locator(
            '[data-qa-id="quick-reservation-reserve-button"]'
        ).first
        await reserve_btn.wait_for(state="visible", timeout=10_000)
        log.info("Clicking Reserve button …")
        await self._move_and_click(page, reserve_btn)
        await self._pause(200, 500)

        # ── 7c: Dismiss the Reservation Waiver modal ──────────────────────────
        waiver_ok = page.locator('.modal-box .modal-footer button.btn-strong').first
        try:
            await waiver_ok.wait_for(state="visible", timeout=8_000)
            log.info("Waiver modal appeared — clicking OK.")
            await self._move_and_click(page, waiver_ok)
            await self._pause(200, 500)
        except Exception:
            log.info("No waiver modal — continuing.")

        # ── 7d: Wait for the checkout page ───────────────────────────────────
        try:
            await page.wait_for_url("**/checkout**", timeout=15_000)
        except Exception:
            pass
        log.info("Checkout page reached: %s", page.url)
        await self._pause(200, 500)

        # ── 7e: Fill CVV inside the PCI iframe ────────────────────────────────
        cvv_frame = page.frame_locator('iframe[name="primaryPCIPaymentIframe"]')
        cvv_input = cvv_frame.locator(
            'input[name="cvv"], input[id*="cvv" i], '
            'input[placeholder*="CVV" i], input[aria-label*="CVV" i], '
            'input[aria-label*="CVC" i], input[type="password"]'
        ).first
        try:
            await cvv_input.wait_for(state="visible", timeout=12_000)
            await cvv_input.fill(self.cvv)
            log.info("CVV entered.")
        except Exception as exc:
            log.warning("Could not fill CVV — iframe may not be ready yet: %s", exc)

        log.info("Arrived at checkout with CVV filled — stopping before Pay.")

        if not self.debug_mode:
            await self._submit_payment(page)

    # ── Step 8: Submit payment (live mode only) ───────────────────────────────
    async def _submit_payment(self, page: Page) -> None:
        pay_btn = page.locator('[data-qa-id="checkout-orderSummary-payBtn"]').first
        await pay_btn.wait_for(state="visible", timeout=15_000)
        log.info("Clicking Pay …")
        await self._move_and_click(page, pay_btn)
        await self._pause(200, 500)

        auth_checkbox = page.locator(
            '[data-qa-id="checkout-orderSummary-modalCheckbox"]'
        ).first
        try:
            await auth_checkbox.wait_for(state="visible", timeout=6_000)
            if not await auth_checkbox.is_checked():
                await self._move_and_click(page, auth_checkbox)
                log.info("Authorization Details: checked consent checkbox.")
            continue_btn = page.locator(
                '[data-qa-id="checkout-orderSummary-continueBtn"]'
            ).first
            await continue_btn.wait_for(state="visible", timeout=5_000)
            await self._move_and_click(page, continue_btn)
            log.info("Authorization Details: clicked Continue.")
            await self._pause(300, 600)
        except Exception:
            pass

        log.info("Payment submitted. Final URL: %s", page.url)

    # ── Helpers ────────────────────────────────────────────────────────────────
    async def _move_and_click(self, page: Page, locator: Locator) -> None:
        """Move the mouse to the element centre before clicking (more human-like)."""
        try:
            box = await locator.bounding_box()
            if box:
                cx = box["x"] + box["width"] / 2
                cy = box["y"] + box["height"] / 2
                await page.mouse.move(cx, cy)
                await page.wait_for_timeout(random.randint(20, 60))
        except Exception:
            pass
        await locator.click()

    async def _pause(self, lo: int = 200, hi: int = 600) -> None:
        """Random pause between lo and hi milliseconds."""
        await asyncio.sleep(random.randint(lo, hi) / 1_000)

    async def _debug_screenshot(self, page: Page, step: str) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = DEBUG_DIR / f"{step}_{ts}.png"
        try:
            await page.screenshot(path=str(path), full_page=True)
            log.error("Debug screenshot saved: %s  (URL: %s)", path, page.url)
        except Exception as e:
            log.error("Could not save debug screenshot: %s", e)


# ── Retry orchestration ────────────────────────────────────────────────────────
RETRY_INTERVAL_S = 30   # target seconds between attempt starts
MAX_SAME_ERROR = 3

# After attempt 1, hold until this wall-clock time before starting attempt 2.
# Allows the script to warm up (login, browser) before the booking window opens.
BOOKING_WINDOW_HOUR = 9
BOOKING_WINDOW_MINUTE = 59


def _seconds_until_booking_window() -> float:
    """Return seconds until BOOKING_WINDOW_HOUR:BOOKING_WINDOW_MINUTE today, or 0 if already past."""
    now = datetime.now()
    target = now.replace(
        hour=BOOKING_WINDOW_HOUR,
        minute=BOOKING_WINDOW_MINUTE,
        second=0,
        microsecond=0,
    )
    return max(0.0, (target - now).total_seconds())


def _balance_line(debug_mode: bool) -> str:
    """Return the 'Drew owes Matt' line for live emails, empty string for debug."""
    if debug_mode:
        return ""
    weeks = get_balance_weeks()
    balance = get_balance()
    week_label = f"{weeks} week{'s' if weeks != 1 else ''}"
    return f"\nDrew owes Matt : ${balance:.2f} ({week_label} × ${WEEKLY_AMOUNT:.2f})\n"


async def run_with_retry(
    debug_mode: bool,
    pause_on_load: bool = False,
    max_attempts: int = MAX_ATTEMPTS,
) -> None:
    """
    Run the booking handler up to max_attempts times, targeting RETRY_INTERVAL_S
    seconds between attempt starts. If an attempt takes longer than the interval
    the next attempt starts immediately. Stops early on success, repeated errors,
    or exhausted attempts.
    """
    error_counts: Counter = Counter()
    last_error: str = ""
    target_date = (datetime.now() + timedelta(weeks=2)).strftime("%m/%d/%Y")

    for attempt in range(1, max_attempts + 1):
        log.info("─── Attempt %d / %d ───", attempt, max_attempts)
        handler = SFParksBookingHandler(
            debug_mode=debug_mode, pause_on_load=pause_on_load
        )
        attempt_start = time.time()
        try:
            await handler.run(attempt=attempt, max_attempts=max_attempts)
            return  # success — email already sent inside run(); stop all retries

        except Exception as exc:
            elapsed = time.time() - attempt_start
            err_str = str(exc)
            if err_str != last_error:
                error_counts.clear()
                last_error = err_str
            error_counts[err_str] += 1
            log.error(
                "Attempt %d failed in %.1fs (%dx same error): %s",
                attempt, elapsed, error_counts[err_str], exc,
            )

            stop_reason = ""
            if error_counts[err_str] >= MAX_SAME_ERROR:
                stop_reason = (
                    f"Giving up — same error seen {error_counts[err_str]} times."
                )
                log.error(stop_reason)

            notify(
                subject=f"[Moderation] SF Parks Booking — FAILED (attempt {attempt}/{max_attempts})",
                body=textwrap.dedent(f"""\
                    SF Parks booking attempt failed.

                    Attempt     : {attempt} / {max_attempts}
                    Mode        : {"Debug (no payment)" if debug_mode else "Live (payment submitted)"}
                    Target      : {target_date}
                    Time        : {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                    Duration    : {elapsed:.1f}s
                    Same-error# : {error_counts[err_str]}
                    Error       : {err_str}
                    {_balance_line(debug_mode)}
                    {stop_reason if stop_reason else (f"Holding until {BOOKING_WINDOW_HOUR:02d}:{BOOKING_WINDOW_MINUTE:02d} before attempt 2." if attempt == 1 and _seconds_until_booking_window() > 0 else f"Next attempt in ~{RETRY_INTERVAL_S}s.") if attempt < max_attempts else "No more attempts."}
                """),
                debug_mode=debug_mode,
            )

            if stop_reason:
                return

            if attempt < max_attempts:
                # After attempt 1: if we're still before the booking window
                # (9:59 AM), hold until then before starting attempt 2.
                if attempt == 1:
                    warmup_wait = _seconds_until_booking_window()
                    if warmup_wait > 0:
                        log.info(
                            "Attempt 1 complete — holding %.0fs until %02d:%02d "
                            "before attempt 2 …",
                            warmup_wait, BOOKING_WINDOW_HOUR, BOOKING_WINDOW_MINUTE,
                        )
                        await asyncio.sleep(warmup_wait)
                        continue

                wait_time = max(0.0, RETRY_INTERVAL_S - elapsed)
                if wait_time > 0:
                    log.info(
                        "Attempt took %.1fs — waiting %.1fs before next attempt …",
                        elapsed, wait_time,
                    )
                    await asyncio.sleep(wait_time)
                else:
                    log.info(
                        "Attempt took %.1fs (> %ds) — starting next attempt immediately.",
                        elapsed, RETRY_INTERVAL_S,
                    )

    log.warning("Exhausted all %d attempts without success.", max_attempts)
    notify(
        subject=f"[Moderation] SF Parks Booking — EXHAUSTED ({max_attempts} attempts)",
        body=textwrap.dedent(f"""\
            SF Parks booking exhausted all retry attempts without success.

            Attempts : {max_attempts} / {max_attempts}
            Mode     : {"Debug (no payment)" if debug_mode else "Live (payment submitted)"}
            Target   : {target_date}
            Time     : {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            Last err : {last_error}
            {_balance_line(debug_mode)}"""),
        debug_mode=debug_mode,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="SF Parks field booking automation"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Submit payment for real (default is debug mode — no payment)",
    )
    parser.add_argument(
        "--pause_on_load",
        action="store_true",
        help="Pause 20s on the login screen before automating (useful for screen recording)",
    )
    parser.add_argument(
        "--max_attempts",
        type=int,
        default=1,
        help="Maximum booking attempts (default: 1 for CLI; scheduled runs use 10)",
    )
    parser.add_argument(
        "--reset_balance",
        action="store_true",
        help="Reset Drew's balance to $0 and exit",
    )
    args = parser.parse_args()

    if args.reset_balance:
        prev = get_balance()
        prev_weeks = get_balance_weeks()
        reset_balance()
        print(
            f"Balance reset. Previous: ${prev:.2f} ({prev_weeks} week(s)). "
            f"last_payment_date set to today."
        )
        raise SystemExit(0)

    debug = not args.live
    mode = "LIVE (payment will be submitted)" if args.live else "DEBUG (no payment)"
    log.info(
        "Starting SF Parks booker — mode: %s, max attempts: %d, "
        "interval: %ds, booking window: %02d:%02d, current balance: $%.2f",
        mode, args.max_attempts, RETRY_INTERVAL_S,
        BOOKING_WINDOW_HOUR, BOOKING_WINDOW_MINUTE, get_balance(),
    )
    asyncio.run(
        run_with_retry(
            debug_mode=debug,
            pause_on_load=args.pause_on_load,
            max_attempts=args.max_attempts,
        )
    )
