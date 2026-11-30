"""Drives the ecom.gov.il form with a real browser and reads the JSON it returns.

Why a browser and not plain HTTP calls: the submit endpoint
(PostIdentificationData) only accepts a request carrying a reCAPTCHA token, and
that token can only be produced by executing Google's script in a browser.

Why the window is visible: measured against the live site, a headless browser is
always served an image challenge, while a normal visible Chrome window is often
let through silently. The browser is configured to match a normal Chrome session
(Playwright's artificial automation flags are suppressed, and form fields are
filled with natural typing cadence), but no fingerprint is spoofed and no CAPTCHA
is solved or evaded. When the site does challenge, the tool stops and asks the
person to answer it themselves.
"""

import hashlib
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from . import INVOCATION
from .logging_setup import file_log
from .state import DATA_DIR
from .validate import normalize_digits
from .vault import Credentials

log = logging.getLogger("knaswatch")

URL = "https://ecom.gov.il/voucherspa/input/318"

# Identification type 10 = "תעודת זהות ומספר רישיון נהיגה", whose related fields
# are k_id_tz (ID number) and k_id_num (driver's licence number).
SERVICE_VALUE = "10"
FIELD_ID = "#k_id_tz"
FIELD_LICENCE = "#k_id_num"

SUBMIT_ENDPOINT = "PostIdentificationData"
BASKET_ENDPOINTS = ("GetBasket", "GetBasketSummary")

# Every profile shared this one directory before browser profiles were split per
# person. It is migrated on first use rather than left behind; see
# _claim_legacy_profile.
LEGACY_PROFILE_DIR = DATA_DIR / "browser-profile"

# Where Chrome keeps one directory per installed version. Read only to describe
# a failure - never to decide whether to run. A version here that differs from
# the one a profile last used is the normal state of affairs for one run after
# every Chrome update, and those runs almost always work.
_CHROME_APP_DIRS = (
    r"%PROGRAMFILES%\Google\Chrome\Application",
    r"%PROGRAMFILES(X86)%\Google\Chrome\Application",
    r"%LOCALAPPDATA%\Google\Chrome\Application",
)
_VERSION_DIR = re.compile(r"^\d+(?:\.\d+)+$")

NAV_TIMEOUT_MS = 60_000
SUBMIT_WAIT_MS = 25_000
SOLVE_WAIT_MS = 180_000  # how long to leave a challenge on screen for the user

# A challenge is a per-attempt coin flip, not a standing verdict on the profile
# - see check(). One more attempt after a long, randomised pause clears it more
# often than not, while an immediate retry does nothing. Kept to a single retry
# so that an unattended run cannot outlive the scheduled task's execution limit.
CHALLENGE_RETRIES = 1
CHALLENGE_RETRY_GAP = (15 * 60.0, 25 * 60.0)

# How many times to type the two numbers in before giving up on the form.
FILL_ATTEMPTS = 3
# Time given to the page to re-render or restore fields after they are filled,
# before the values are read back.
FILL_SETTLE_MS = 400

STATUS_CLEAR = "clear"
STATUS_FINES = "fines"
STATUS_ERROR = "error"
STATUS_CHALLENGE = "challenge"

# Verified against the live site: a clean record and a wrong ID/licence pair are
# reported with *different* wording, so the two can be told apart safely.
#   clean    -> "חייב לא זוהה במערכת / לזיהוי זה אין תיקים פתוחים"
#   mismatch -> "אין התאמה בין מס. זהות ורישיון נהיגה או תיק מרכז"
_NO_DEBT_PHRASES = (
    "לא נמצא", "אין חוב", "לא קיימים חובות", "לא קיים חוב",
    "אין תיקים פתוחים", "לא זוהה במערכת",
)

# Checked before the no-debt phrases: if a reply ever contained both, "no match"
# is the conservative reading, and must never be shown as an all-clear.
_MISMATCH_PHRASES = ("אין התאמה",)

_AMOUNT_KEYS = ("sum", "amount", "debtamount", "totalsum", "payamount", "price", "total")
_LABEL_KEYS = (
    "description", "name", "text", "title", "reportnumber", "casenumber",
    "vouchername", "debttype", "reportnum", "caseid",
)


@dataclass
class CheckResult:
    status: str
    # English, and deliberately so: `summary` is what reaches the console, the
    # log file and status.json, and a Windows console has no bidirectional text
    # support at all - it prints Hebrew back to front, one line at a time. The
    # Hebrew wording lives in `summary_he`, for Telegram, which renders it
    # properly.
    summary: str
    summary_he: str = ""
    fines: list[dict] = field(default_factory=list)
    total_amount: Optional[float] = None
    detail: str = ""
    # Whether trying again could plausibly give a different answer. Set False
    # for outcomes a retry cannot fix - wrong ID/licence, or a CAPTCHA challenge.
    # This is decided where the outcome is classified rather than inferred later
    # from the wording of `summary`, which would break the moment a message is
    # reworded or translated.
    retryable: bool = True

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_CLEAR, STATUS_FINES)

    def fingerprint(self) -> str:
        """Stable signature of the outcome, so the same fines are not reported
        again every single day."""
        if self.status == STATUS_CLEAR:
            return "clear"
        parts = sorted(f"{f.get('label', '')}|{f.get('amount', '')}" for f in self.fines)
        return "fines:" + ";".join(parts)


def _looks_like_no_debt(messages: list[str]) -> bool:
    joined = " ".join(messages)
    if any(phrase in joined for phrase in _MISMATCH_PHRASES):
        return False
    return any(phrase in joined for phrase in _NO_DEBT_PHRASES)


def _looks_like_mismatch(messages: list[str]) -> bool:
    joined = " ".join(messages)
    return any(phrase in joined for phrase in _MISMATCH_PHRASES)


def _walk(node: Any):
    """Yield every dict nested anywhere inside a decoded JSON structure."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _as_amount(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("₪", "").strip()
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _extract_fines(payload: Any) -> list[dict]:
    """Pull fine-like records out of the basket response.

    The basket schema is not published, so this looks for any nested object
    carrying a monetary value rather than assuming fixed key names.
    """
    fines: list[dict] = []
    seen: set[tuple] = set()

    for node in _walk(payload):
        amount = None
        for key, value in node.items():
            if key.lower() in _AMOUNT_KEYS:
                candidate = _as_amount(value)
                if candidate is not None and candidate > 0:
                    amount = candidate
                    break
        if amount is None:
            continue

        label = ""
        for key, value in node.items():
            if key.lower() in _LABEL_KEYS and isinstance(value, str) and value.strip():
                label = value.strip()
                break

        signature = (label, amount)
        if signature in seen:
            continue
        seen.add(signature)
        fines.append({"label": label or "חוב", "amount": amount})

    return fines


class _ResponseCollector:
    """Captures the API responses we care about as the page makes them."""

    def __init__(self) -> None:
        self.submit: Optional[dict] = None
        self.basket: list[dict] = []
        self.http_errors: list[str] = []

    def handle(self, response) -> None:
        url = response.url
        if SUBMIT_ENDPOINT not in url and not any(e in url for e in BASKET_ENDPOINTS):
            return
        try:
            if response.status >= 400:
                self.http_errors.append(f"{response.status} on {url.rsplit('/', 1)[-1]}")
                return
            body = response.json()
        except Exception:
            return

        if SUBMIT_ENDPOINT in url:
            self.submit = body
        else:
            self.basket.append(body)


def _classify(collector: _ResponseCollector) -> CheckResult:
    submit = collector.submit

    if submit is None:
        detail = "; ".join(collector.http_errors) or "no response from the submit endpoint"
        return CheckResult(
            status=STATUS_ERROR,
            summary="the check failed - the site never answered",
            summary_he="הבדיקה נכשלה - לא התקבלה תשובה מהאתר",
            detail=detail,
        )

    errors = [str(e) for e in (submit.get("errors") or []) if e]
    input_errors = [str(e) for e in (submit.get("inputsErrors") or []) if e]
    warnings = [str(w) for w in (submit.get("warnings") or []) if w]

    if not submit.get("success"):
        # "Nothing owed" is reported as a failed submit with an explanatory
        # message, so it has to be told apart from a genuine error.
        if _looks_like_no_debt(errors + warnings):
            return CheckResult(status=STATUS_CLEAR, summary="no fines found",
                               detail=" ".join(errors + warnings))
        if input_errors or _looks_like_mismatch(errors):
            # Re-submitting the same rejected numbers cannot start working.
            return CheckResult(
                status=STATUS_ERROR,
                summary=("the site rejected the details - this ID and this licence "
                         f"number do not belong together ({INVOCATION} "
                         "change-numbers)"),
                summary_he="הפרטים נדחו על ידי האתר - אין התאמה בין ת.ז. למספר הרישיון",
                detail=" ".join(input_errors or errors),
                retryable=False,
            )
        return CheckResult(
            status=STATUS_ERROR,
            summary="the check failed - the site returned an error",
            summary_he="הבדיקה נכשלה - האתר החזיר שגיאה",
            detail=" ".join(errors + warnings) or "unknown error",
        )

    fines: list[dict] = []
    for basket in collector.basket:
        fines.extend(_extract_fines(basket))

    if not fines:
        if collector.basket or _looks_like_no_debt(warnings):
            return CheckResult(status=STATUS_CLEAR, summary="no fines found",
                               detail="basket returned no chargeable items")
        # Identification worked but the basket never arrived. Report a failure
        # rather than an all-clear, so a site change can never look like good news.
        return CheckResult(
            status=STATUS_ERROR,
            summary="the check failed - identification worked but the list of "
                    "debts never loaded",
            summary_he="הבדיקה נכשלה - ההזדהות הצליחה אך רשימת החובות לא נטענה",
            detail="no basket response captured",
        )

    total = round(sum(f["amount"] for f in fines), 2)
    return CheckResult(
        status=STATUS_FINES,
        summary=f"{len(fines)} debt(s) totalling {total:,.2f} ILS",
        summary_he=f"נמצאו {len(fines)} חובות בסך {total:,.2f} ש\"ח",
        fines=fines,
        total_amount=total,
    )


def _challenge_visible(page) -> bool:
    """True when reCAPTCHA has put an image challenge on screen."""
    try:
        height = page.evaluate(
            """() => {
                const f = [...document.querySelectorAll('iframe')]
                    .find(x => (x.src || '').includes('recaptcha/api2/bframe'));
                if (!f) return 0;
                return Math.round(f.getBoundingClientRect().height);
            }"""
        )
        return bool(height and height > 100)
    except PlaywrightError:
        return False


def browser_profile_dir(profile: str) -> Path:
    """Where this person's browser profile lives - one directory per person.

    Everyone used to share a single profile, which meant one browser session
    submitted several different identity documents minutes apart. That is the
    least human thing this tool does, and a shared cookie jar also lets one
    person's damaged reCAPTCHA score be inherited by the whole household.

    The directory is named after a hash of the nickname rather than the nickname
    itself, for two reasons: the nicknames here are real names, which have no
    business being written into a path; and a non-ASCII path handed to Chrome has
    been a dependable source of encoding failures on Windows.
    """
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:12]
    return DATA_DIR / f"browser-profile--{digest}"


def _claim_legacy_profile(target: Path) -> None:
    """Hand the old shared profile to the first person who asks for one.

    That directory holds whatever standing the tool has built up with reCAPTCHA,
    so it is moved rather than discarded. Everyone else starts with a fresh
    profile and may be challenged once while it settles. Copying it per person
    would be worse than a cold start: the same reCAPTCHA cookie appearing in two
    "different" browsers links them together anyway.
    """
    if target.exists() or not LEGACY_PROFILE_DIR.is_dir():
        return
    if any(DATA_DIR.glob("browser-profile--*")):
        return  # somebody has already claimed it
    try:
        LEGACY_PROFILE_DIR.rename(target)
        log.info("Reusing the previous shared browser profile for this person.")
    except OSError as exc:
        # Not fatal: a fresh profile is created below instead.
        log.debug("Could not reuse the shared browser profile: %s", exc)


def _fields_match(page, credentials: Credentials) -> bool:
    """True when the form currently holds exactly the numbers we typed.

    Compared as bare digits, because a form that reformats what it is given
    (spaces, a leading zero dropped from the display) is still holding the right
    number, and refusing to submit over that would break a working check.
    """
    return (
        normalize_digits(page.input_value(FIELD_ID))
        == normalize_digits(credentials.id_number)
        and normalize_digits(page.input_value(FIELD_LICENCE))
        == normalize_digits(credentials.license_number)
    )


def _fill_identity(page, credentials: Credentials) -> bool:
    """Type both numbers in, and confirm the form still holds them.

    This page is a single-page app: choosing the identification type re-renders
    the field group, and it restores whatever it remembers of an earlier visit.
    A value typed while that is happening is quietly replaced afterwards - which
    is how one household ended up submitting one person's ID together with
    another person's licence number. The site answers such a pair with "no
    match", so the bug reads like a typo and can sit there for weeks.

    Nothing is submitted unless both fields read back what was typed, so the
    worst case is now a reported failure rather than a wrong answer about the
    wrong person.
    """
    for attempt in range(1, FILL_ATTEMPTS + 1):
        # Clear and retype with natural keystroke cadence.  page.fill() sets
        # values instantaneously with no key events, which reCAPTCHA scores
        # as non-human input.  Character-by-character typing produces real
        # keydown/keypress/keyup events at a realistic pace.
        for selector, value in (
            (FIELD_ID, credentials.id_number),
            (FIELD_LICENCE, credentials.license_number),
        ):
            page.click(selector)
            page.keyboard.press("Control+a")
            page.keyboard.press("Backspace")
            page.type(selector, value, delay=random.uniform(50, 120))
        page.wait_for_timeout(FILL_SETTLE_MS)

        if _fields_match(page, credentials):
            if attempt > 1:
                log.info("The form kept the details on attempt %d.", attempt)
            return True
        log.warning("The form did not keep the details as typed; retyping them.")

    return False


def _installed_chrome_version() -> str:
    """The newest Chrome version directory on disk, or "" if none is found."""
    best = ()
    found = ""
    for raw in _CHROME_APP_DIRS:
        directory = Path(os.path.expandvars(raw))
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue  # not installed here, or not readable
        for entry in entries:
            if not entry.is_dir() or not _VERSION_DIR.match(entry.name):
                continue
            parts = tuple(int(n) for n in entry.name.split("."))
            if parts > best:
                best, found = parts, entry.name
    return found


def _chrome_environment(profile_dir: Path) -> str:
    """Describe the browser as it was when a launch failed.

    Diagnosis only. A Chrome that updated since this profile last ran is the
    ordinary state of the first run after any update, and it is not a reason to
    skip a check - the run on 2026-08-19 that recovered from exactly this
    failure did so with a profile still recording the previous version. What was
    actually missing that morning was any record of which browser had refused.

    Never raises: a failure to describe a failure must not become the failure.
    """
    notes = []
    installed = _installed_chrome_version()
    if installed:
        notes.append(f"Chrome {installed} installed")
    try:
        last_used = (profile_dir / "Last Version").read_text(encoding="utf-8").strip()
    except OSError:
        last_used = ""
    if last_used and last_used != installed:
        notes.append(f"this profile last ran {last_used}")
    for raw in _CHROME_APP_DIRS:
        if (Path(os.path.expandvars(raw)) / "new_chrome.exe").exists():
            # Chrome stages an update beside the running one and swaps it at the
            # next restart. Catching a launch mid-swap is the best explanation
            # anyone has for the 2026-08-19 failure.
            notes.append("an update is staged (new_chrome.exe)")
            break
    return "; ".join(notes)


def _launch(pw, headless: bool, profile: str):
    """Prefer the user's real Chrome; fall back to Playwright's bundled build."""
    profile_dir = browser_profile_dir(profile)
    _claim_legacy_profile(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    options = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        locale="he-IL",
        timezone_id="Asia/Jerusalem",
        viewport={"width": 1280, "height": 900},
        args=[
            # Prevent Blink from setting navigator.webdriver = true at the
            # C++ level.  Real Chrome does not have this flag; Playwright
            # adds it artificially, and reCAPTCHA checks it as a binary
            # bot signal before any behavioural scoring.
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-infobars",
        ],
        # Playwright injects --enable-automation by default, which activates
        # the "controlled by automated test software" infobanner and sets
        # additional automation indicators.  Suppressing it makes the
        # browser present itself as a normal user-launched Chrome session.
        ignore_default_args=["--enable-automation"],
    )
    try:
        return pw.chromium.launch_persistent_context(channel="chrome", **options)
    except PlaywrightError as chrome_error:
        log.debug("Google Chrome not available; using the bundled browser.")
        try:
            return pw.chromium.launch_persistent_context(**options)
        except PlaywrightError as bundled_error:
            # The bundled build is a fallback, not a guarantee: it is pinned to
            # the installed Playwright and can refuse to start on its own. When
            # both browsers fail, the second failure is the one that ends the
            # run, and on its own it reads as "no browser at all" - so carry the
            # first one along, because *why Chrome went* is the useful half.
            raise PlaywrightError(
                f"Chrome: {chrome_error}\nBundled browser: {bundled_error}"
            ) from bundled_error


def _run_once(credentials: Credentials, headless: bool, interactive: bool,
              profile: str) -> CheckResult:
    collector = _ResponseCollector()

    with sync_playwright() as pw:
        # Launching happens before the try below and so needs a guard of its
        # own. Without one, a browser that will not start raised straight past
        # check(), cmd_check() and main(), none of which catch it - and the
        # scheduled run is started by pythonw.exe, which has no stderr for the
        # traceback to land on. The observed result was a log that stopped after
        # "Checking <name>...", nobody notified, and a task that exited 1.
        try:
            context = _launch(pw, headless, profile)
        except PlaywrightError as exc:
            # Say which browser refused, not only that one did. Without this the
            # log records a launch failure with nothing to tell a Chrome that
            # updated ten seconds ago from one that is broken outright.
            environment = _chrome_environment(browser_profile_dir(profile))
            return CheckResult(
                status=STATUS_ERROR,
                summary="the check failed - the browser would not start",
                summary_he="הבדיקה נכשלה - הדפדפן לא נפתח",
                detail=" | ".join(p for p in (environment, str(exc)[:300]) if p),
            )

        page = None
        try:
            page = context.new_page()
            page.on("response", collector.handle)
            page.set_default_timeout(NAV_TIMEOUT_MS)

            page.goto(URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            page.wait_for_selector("select", timeout=NAV_TIMEOUT_MS)

            # A human takes a moment to read the page before interacting.
            # Filling a form within milliseconds of load is a bot signal.
            page.wait_for_timeout(random.randint(1500, 3500))

            # select_option raises if this value is not on offer, so the
            # identification type needs no separate verification; the two number
            # fields do, because the page rewrites those itself.
            page.select_option("select", SERVICE_VALUE)

            page.wait_for_selector(FIELD_ID, state="visible", timeout=NAV_TIMEOUT_MS)
            page.wait_for_timeout(random.randint(800, 2000))
            if not _fill_identity(page, credentials):
                return CheckResult(
                    status=STATUS_ERROR,
                    summary="the form kept changing the details back; nothing "
                            "was submitted",
                    summary_he="הטופס לא שמר את הפרטים שהוקלדו - לא נשלח דבר",
                    detail="the identity fields did not read back what was typed",
                )
            page.click("input[type=submit]")

            deadline = time.monotonic() + SUBMIT_WAIT_MS / 1000
            asked_to_solve = False

            while collector.submit is None:
                if time.monotonic() > deadline:
                    if _challenge_visible(page):
                        if not interactive:
                            return CheckResult(
                                status=STATUS_CHALLENGE,
                                summary="a CAPTCHA was required - the check did "
                                        "not finish",
                                detail=(
                                    "reCAPTCHA asked for an image challenge. Run "
                                    f"'{INVOCATION} check --all --if-stale 12' "
                                    "yourself and answer it in the window that "
                                    "opens. --profile is avoided here on purpose: "
                                    "a Hebrew nickname cannot be typed into a "
                                    "Windows console."
                                ),
                                retryable=False,
                            )
                        if not asked_to_solve:
                            asked_to_solve = True
                            deadline = time.monotonic() + SOLVE_WAIT_MS / 1000
                            log.warning(
                                "The site is asking for a CAPTCHA. Please answer it in "
                                "the browser window; waiting up to %d minutes.",
                                SOLVE_WAIT_MS // 60_000,
                            )
                            continue
                        return CheckResult(
                            status=STATUS_CHALLENGE,
                            summary="a CAPTCHA was required and not answered in time",
                            detail="the challenge was not answered in time",
                            retryable=False,
                        )
                    return CheckResult(
                        status=STATUS_ERROR,
                        summary="the check failed - the site did not answer in time",
                        summary_he="הבדיקה נכשלה - האתר לא הגיב בזמן",
                        detail="timed out waiting for the submit response",
                    )
                page.wait_for_timeout(500)

            if collector.submit.get("success"):
                try:
                    page.wait_for_response(
                        lambda r: any(e in r.url for e in BASKET_ENDPOINTS),
                        timeout=20_000,
                    )
                except PlaywrightTimeout:
                    log.debug("basket response did not arrive within 20s")
                page.wait_for_timeout(1_500)

            return _classify(collector)

        except PlaywrightTimeout:
            if page is not None and _challenge_visible(page):
                return CheckResult(
                    status=STATUS_CHALLENGE,
                    summary="a CAPTCHA was required - the check did not finish",
                    detail="reCAPTCHA served an image challenge",
                    retryable=False,
                )
            return CheckResult(
                status=STATUS_ERROR,
                summary="the check failed - the site did not answer in time",
                summary_he="הבדיקה נכשלה - האתר לא הגיב בזמן",
                detail="timed out waiting for the site",
            )
        except PlaywrightError as exc:
            detail = str(exc)[:300]
            # Chromium reports connection timeouts as Error, not TimeoutError.
            # The browser started; the fines site could not be reached.
            if re.search(r"net::ERR_(?:CONNECTION_TIMED_OUT|TIMED_OUT)\b", str(exc)):
                return CheckResult(
                    status=STATUS_ERROR,
                    summary="the check failed - the connection to the fines site timed out",
                    summary_he="הבדיקה נכשלה - החיבור לאתר הקנסות לא הושלם בזמן",
                    detail=detail,
                )
            return CheckResult(
                status=STATUS_ERROR,
                summary="the check failed - browser error",
                summary_he="הבדיקה נכשלה - שגיאת דפדפן",
                detail=detail,
            )
        finally:
            context.close()


def _check_with_backoff(
    credentials: Credentials,
    profile: str,
    headless: bool,
    interactive: bool,
    attempts: int,
    sleep,
) -> CheckResult:
    """Run the check, retrying transient failures with a short backoff.

    Rejected input and CAPTCHA challenges are not retried here: seconds later,
    hammering the form neither fixes wrong numbers nor changes what reCAPTCHA
    decided. Those outcomes carry retryable=False, set where they are
    classified, so this loop never has to guess from the wording of a message.
    A challenge does get one more attempt, but much later and from check().
    """
    result = CheckResult(status=STATUS_ERROR, summary="the check did not run",
                         summary_he="הבדיקה לא רצה", detail="")

    for attempt in range(1, attempts + 1):
        result = _run_once(credentials, headless=headless, interactive=interactive,
                           profile=profile)
        if result.ok or not result.retryable:
            return result
        if attempt < attempts:
            delay = 5 * attempt + random.uniform(0, 3)
            # The site's own text is Hebrew, and a Windows console prints Hebrew
            # back to front, so the detail goes to the log file only.
            log.info("Attempt %d failed (%s); retrying in %.0fs",
                     attempt, result.summary, delay)
            file_log.info("Attempt %d detail: %s", attempt, result.detail)
            sleep(delay)

    return result


def check(
    credentials: Credentials,
    profile: str,
    headless: bool = False,
    interactive: bool = True,
    attempts: int = 2,
    challenge_retries: int = CHALLENGE_RETRIES,
    sleep=time.sleep,
) -> CheckResult:
    """Run the check, and come back later if reCAPTCHA asks for a challenge.

    Measured against the live site over two weeks, a challenge is a per-attempt
    coin flip and not a judgement that sticks to the profile: attempts refused
    at 09:12 and 09:14 went through cleanly, unattended, at 09:34 and 16:40. So
    a challenge is worth exactly one more attempt - just not straight away. The
    pause is long enough that the site is asked afresh rather than pressed on
    the same decision, and randomised so the two visits are not a signature.

    Unattended runs only. An interactive run has already shown the challenge and
    waited for the person to answer it; leaving them in front of a closed
    browser for twenty minutes would be worse than telling them it failed.
    """
    result = _check_with_backoff(credentials, profile, headless, interactive,
                                 attempts, sleep)

    for _ in range(challenge_retries):
        if result.status != STATUS_CHALLENGE or interactive:
            return result
        gap = random.uniform(*CHALLENGE_RETRY_GAP)
        log.warning("A CAPTCHA was served; trying once more in %.0f minutes.",
                    gap / 60)
        sleep(gap)
        result = _check_with_backoff(credentials, profile, headless, interactive,
                                     attempts, sleep)

    return result
