"""A real fine, driven through the whole tool.

Every profile has always come back clean, so the one path that actually matters
- a fine exists, and somebody has to be told - has never run against the live
site. This exercises it end to end with a fabricated site response: the real
classifier, the real notify decision, the real scope filtering, the real
message, and the real fingerprint bookkeeping. Only two things are stubbed, and
only because they leave the machine: the browser and the Telegram HTTP call.
"""

import argparse
import contextlib
import io
import logging
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from knaswatch import __main__ as cli  # noqa: E402
from knaswatch import notify, permits, state, vault  # noqa: E402
from knaswatch.checker import (  # noqa: E402
    STATUS_CHALLENGE,
    STATUS_CLEAR,
    STATUS_ERROR,
    STATUS_FINES,
    CheckResult,
    _classify,
    _ResponseCollector,
)
from knaswatch.permits import STATUS_PERMIT, PermitResult  # noqa: E402
from knaswatch.vault import Credentials, Recipient, TelegramConfig  # noqa: E402

# The delivery-failure tests make the real notify module log real errors. They
# are expected, and printing them next to the results reads like a failure.
_app_log = logging.getLogger("knaswatch")
_app_log.addHandler(logging.NullHandler())
_app_log.propagate = False

PROFILE = "יעל אלון"
SPEEDING = ("דוח מהירות - נהיגה במהירות של 96 קמ\"ש", 750.0)
PHONE = ("שימוש בטלפון בזמן נהיגה", 300.0)


def _site_result(*fines):
    """Build a CheckResult the way a real visit would: hand the site's own JSON
    to the classifier rather than constructing the verdict by hand."""
    collector = _ResponseCollector()
    collector.submit = {"success": True, "errors": [], "warnings": [], "inputsErrors": []}
    collector.basket = [
        {"items": [{"description": label, "sum": amount} for label, amount in fines]}
    ]
    return _classify(collector)


def _clean_result():
    collector = _ResponseCollector()
    collector.submit = {
        "success": False,
        "errors": ["חייב לא זוהה במערכת / לזיהוי זה אין תיקים פתוחים"],
        "warnings": [],
        "inputsErrors": [],
    }
    return _classify(collector)


class _Install:
    """One KnasWatch installation, held in memory.

    The vault, config.json, state.json, the browser and Telegram are all
    replaced, so the test drives cmd_check itself - the loop, the notify
    decision and the fingerprint write - and not a re-implementation of it.
    """

    def __init__(self, recipients, notify_all_clear=False, profiles=(PROFILE,),
                 vehicles=()):
        self.profiles = list(profiles)
        self.recipients = list(recipients)
        self.vehicles = list(vehicles)
        self.config = {"profiles": list(profiles), "notify_all_clear": notify_all_clear}
        self.saved = {}       # what state.json would hold
        self.sent = []        # (chat_id, text) that reached Telegram
        self.sending_fails = False
        self.results = {}     # profile -> what the site says this run
        self.permits = {}     # plate -> what the dataset says this run
        self.order = []       # ("permit", plate) / ("site", profile), in order
        self.check_options = []
        self._undo = []

    # -- patching ------------------------------------------------------------

    def _patch(self, obj, name, value):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def __enter__(self):
        log = logging.getLogger("knaswatch-test")
        log.addHandler(logging.NullHandler())
        log.propagate = False

        self._patch(cli, "log", log)
        # The gap between people is real behaviour, but nobody should wait
        # minutes for a test to finish.
        self._patch(cli, "_profile_gap_seconds", lambda interactive: 0.0)
        self._patch(cli, "check", self._check)
        self._patch(cli, "check_permit", self._check_permit)

        self._patch(vault, "load_credentials",
                    lambda p: Credentials("000000018", "1234567") if p in self.profiles else None)
        self._patch(vault, "load_telegram", lambda: TelegramConfig("123:token", "1"))
        self._patch(vault, "load_recipients", lambda: list(self.recipients))
        # Without this the test would read the vehicles of whoever is running
        # it, and go and ask data.gov.il about them.
        self._patch(vault, "load_vehicles", lambda: list(self.vehicles))

        self._patch(state, "list_profiles", lambda: list(self.profiles))
        self._patch(state, "load_config", lambda: dict(self.config))
        self._patch(state, "get_profile_state", lambda p: dict(self.saved.get(p, {})))
        self._patch(state, "update_profile_state", self._update)
        self._patch(state, "hours_since_success", lambda p: None)

        # The single point where data would leave the machine.
        self._patch(notify, "send_to_chat", self._send)
        return self

    def __exit__(self, *exc):
        for obj, name, original in reversed(self._undo):
            setattr(obj, name, original)
        return False

    # -- stubs ---------------------------------------------------------------

    def _check(self, credentials, profile, headless=False, interactive=True, **options):
        self.order.append(("site", profile))
        self.check_options.append(options)
        return self.results[profile]

    def _check_permit(self, plate, client=None):
        self.order.append(("permit", plate))
        return self.permits[plate]

    def _send(self, token, chat_id, text):
        if self.sending_fails:
            raise notify.NotifyError("Telegram is unreachable")
        self.sent.append((chat_id, text))

    def _update(self, profile, *, status, fingerprint=None, summary="",
                failures=0, success=False, automatic=False):
        stamp = state.datetime.now(timezone.utc).isoformat()
        previous = self.saved.get(profile, {})
        self.saved[profile] = {
            "checked_at": stamp,
            "last_automatic_check_at": stamp if automatic else previous.get("last_automatic_check_at"),
            "status": status,
            "fingerprint": fingerprint,
            "summary": summary,
            "consecutive_failures": failures,
            "success": success,
        }

    # -- driving -------------------------------------------------------------

    def run_day(self, **results):
        """One scheduled run. Returns the messages sent during it."""
        self.results = dict(results)
        before = len(self.sent)
        self.exit_code = cli.cmd_check(argparse.Namespace(
            all=True, profile=None, headless=False, unattended=True,
            force_notify=False, if_stale=None,
        ))
        return self.sent[before:]


def _two_phones():
    return [Recipient("111", "me", ()), Recipient("222", "יעל", ())]


# --- the fine reaches people ------------------------------------------------

def test_a_fine_reaches_every_recipient():
    with _Install(_two_phones()) as install:
        messages = install.run_day(**{PROFILE: _site_result(SPEEDING)})

    assert [chat for chat, _ in messages] == ["111", "222"], messages
    assert install.exit_code == 0


def test_the_message_names_the_fine_the_amount_and_the_total():
    with _Install(_two_phones()) as install:
        (_, body), _ = install.run_day(**{PROFILE: _site_result(SPEEDING, PHONE)})

    assert "🚨" in body
    assert PROFILE in body
    assert "750.00" in body and "300.00" in body, "each fine must be listed"
    assert "1,050.00" in body, "the total must be there"
    assert "דוח מהירות" in body
    assert "ecom.gov.il" in body, "the message should link to where you pay"


def test_the_fine_is_recorded_as_reported():
    with _Install(_two_phones()) as install:
        install.run_day(**{PROFILE: _site_result(SPEEDING)})

    saved = install.saved[PROFILE]
    assert saved["status"] == STATUS_FINES
    assert saved["fingerprint"], "a delivered fine must be fingerprinted"


# --- it does not turn into daily nagging ------------------------------------

def test_the_same_fine_is_silent_the_next_day():
    with _Install(_two_phones()) as install:
        first = install.run_day(**{PROFILE: _site_result(SPEEDING)})
        second = install.run_day(**{PROFILE: _site_result(SPEEDING)})

    assert len(first) == 2
    assert second == [], "an unchanged fine must not be reported again"


def test_a_second_fine_reopens_the_alert():
    with _Install(_two_phones()) as install:
        install.run_day(**{PROFILE: _site_result(SPEEDING)})
        messages = install.run_day(**{PROFILE: _site_result(SPEEDING, PHONE)})

    assert len(messages) == 2, "a new fine is news even though the old one was reported"
    assert "1,050.00" in messages[0][1]


def test_paying_the_fine_is_reported_even_with_all_clear_off():
    """The daily all-clear is off here, so this message can only come from the
    debt having disappeared - which is exactly what you want to hear."""
    with _Install(_two_phones(), notify_all_clear=False) as install:
        install.run_day(**{PROFILE: _site_result(SPEEDING)})
        messages = install.run_day(**{PROFILE: _clean_result()})

    assert len(messages) == 2, messages
    assert "✅" in messages[0][1]
    assert install.saved[PROFILE]["status"] == STATUS_CLEAR


# --- daily success and failure notifications --------------------------------


def test_no_fines_is_reported_on_each_successful_day_when_enabled():
    with _Install(_two_phones(), notify_all_clear=True) as install:
        first = install.run_day(**{PROFILE: _clean_result()})
        second = install.run_day(**{PROFILE: _clean_result()})

    for messages in (first, second):
        assert [chat for chat, _ in messages] == ["111", "222"], messages
        assert all("✅" in body and PROFILE in body for _, body in messages)
    assert install.exit_code == 0


def test_the_first_failed_fines_run_alerts_every_recipient():
    failed = CheckResult(
        status=STATUS_ERROR,
        summary="the check failed - the site did not answer in time",
        detail="timed out waiting for the submit response",
    )
    with _Install(_two_phones(), notify_all_clear=True) as install:
        install.run_day(**{PROFILE: _clean_result()})
        messages = install.run_day(**{PROFILE: failed})

    assert [chat for chat, _ in messages] == ["111", "222"], messages
    assert all("✅" not in body and PROFILE in body for _, body in messages)
    assert install.exit_code == 1
    assert install.saved[PROFILE]["consecutive_failures"] == 1
    assert not install.saved[PROFILE]["success"]


def test_failed_fines_runs_alert_even_when_all_clear_is_disabled():
    failed = CheckResult(status=STATUS_ERROR, summary="the check failed")
    with _Install(_two_phones(), notify_all_clear=False) as install:
        first = install.run_day(**{PROFILE: failed})
        second = install.run_day(**{PROFILE: failed})

    assert len(first) == len(second) == 2
    assert install.exit_code == 1


def test_each_unfinished_captcha_run_alerts_every_recipient():
    challenged = CheckResult(
        status=STATUS_CHALLENGE,
        summary="the site asked for a CAPTCHA",
        retryable=False,
    )
    with _Install(_two_phones()) as install:
        first = install.run_day(**{PROFILE: challenged})
        second = install.run_day(**{PROFILE: challenged})

    assert len(first) == len(second) == 2
    assert install.exit_code == 1


# --- a fine is never lost ---------------------------------------------------

def test_a_fine_nobody_could_be_told_about_is_reported_the_next_day():
    """The failure that matters most: Telegram is down on the day the fine
    appears. The fingerprint must not advance, or the fine is buried forever."""
    with _Install(_two_phones()) as install:
        install.sending_fails = True
        assert install.run_day(**{PROFILE: _site_result(SPEEDING)}) == []
        assert install.exit_code == 1
        assert not install.saved[PROFILE]["fingerprint"], "nobody heard; do not mark it reported"

        install.sending_fails = False
        recovered = install.run_day(**{PROFILE: _site_result(SPEEDING)})

    assert len(recovered) == 2, "the same fine must be retried until somebody hears"
    assert install.saved[PROFILE]["fingerprint"]


def test_one_phone_being_blocked_does_not_silence_the_other():
    class _OnlyFirstWorks(_Install):
        def _send(self, token, chat_id, text):
            if chat_id == "222":
                raise notify.NotifyError("bot was blocked by the user")
            self.sent.append((chat_id, text))

    with _OnlyFirstWorks(_two_phones()) as install:
        messages = install.run_day(**{PROFILE: _site_result(SPEEDING)})
        assert [chat for chat, _ in messages] == ["111"], messages
        assert install.exit_code == 1, "a failed recipient is still an error"
        # One person heard, so the result counts as reported and is not repeated.
        assert install.saved[PROFILE]["fingerprint"]
        assert install.run_day(**{PROFILE: _site_result(SPEEDING)}) == []


# --- household routing ------------------------------------------------------

def test_a_scoped_recipient_hears_nothing_about_other_people():
    recipients = [Recipient("111", "me", ()), Recipient("333", "אבא", ("מתן אלון",))]
    with _Install(recipients) as install:
        messages = install.run_day(**{PROFILE: _site_result(SPEEDING)})

    assert [chat for chat, _ in messages] == ["111"], messages


def test_each_persons_fine_is_reported_separately():
    with _Install(_two_phones(), profiles=("מתן אלון", PROFILE)) as install:
        messages = install.run_day(**{
            "מתן אלון": _clean_result(),
            PROFILE: _site_result(SPEEDING),
        })

    fines = [body for _, body in messages if "🚨" in body]
    assert len(fines) == 2, "both phones hear about the one person who owes money"
    assert all(PROFILE in body for body in fines)


# --- the cars, in the same run ----------------------------------------------

PLATE = "4701479"


def _permit(status=STATUS_PERMIT):
    return PermitResult(
        plate=PLATE,
        status=status,
        summary="has a disabled parking permit",
        summary_he=f"לרכב מספר {PLATE} יש תג נכה",
    )


def test_the_permits_are_checked_before_the_browser_is_opened():
    """The whole reason the permit check exists where it does: it cannot be
    stopped by a CAPTCHA, so it must not be standing behind one."""
    with _Install(_two_phones(), vehicles=[PLATE]) as install:
        install.permits = {PLATE: _permit()}
        install.run_day(**{PROFILE: _site_result(SPEEDING)})

    assert install.order == [("permit", PLATE), ("site", PROFILE)], install.order


def test_a_car_is_reported_even_when_the_site_asks_for_a_captcha():
    challenged = CheckResult(
        status=STATUS_CHALLENGE,
        summary="the site asked for a CAPTCHA",
        retryable=False,
    )
    with _Install(_two_phones(), vehicles=[PLATE]) as install:
        install.permits = {PLATE: _permit()}
        messages = install.run_day(**{PROFILE: challenged})

    assert [body for _, body in messages if PLATE in body], messages
    assert install.exit_code == 1, "the fines half still failed"


def test_a_car_answer_is_sent_again_the_next_day():
    """Unlike a fine, an unchanged permit is still worth saying out loud - that
    is what was asked for."""
    with _Install(_two_phones(), vehicles=[PLATE]) as install:
        install.permits = {PLATE: _permit()}
        first = install.run_day(**{PROFILE: _clean_result()})
        second = install.run_day(**{PROFILE: _clean_result()})

    assert [chat for chat, body in first if PLATE in body] == ["111", "222"]
    assert [chat for chat, body in second if PLATE in body] == ["111", "222"]


def test_a_car_nobody_could_be_told_about_is_not_recorded_as_checked():
    """An undelivered answer must not let --if-stale skip the retry."""
    with _Install(_two_phones(), vehicles=[PLATE]) as install:
        install.permits = {PLATE: _permit()}
        install.sending_fails = True
        install.run_day(**{PROFILE: _clean_result()})
        key = permits.state_key(PLATE)
        recorded = install.saved[key]

    assert recorded["status"] == STATUS_PERMIT
    assert not recorded["success"], "an undelivered answer is not a finished check"


def test_weekly_policy_does_not_retry_a_failed_check_at_later_triggers():
    error = CheckResult(status=STATUS_ERROR, summary="connection timed out")
    with _Install(_two_phones()) as install:
        install.config["automatic_fines_every_days"] = 7
        first = install.run_day(**{PROFILE: error})
        second = install.run_day()
        assert install.order == [("site", PROFILE)], install.order
        assert len(first) == 2 and not second, (first, second)
        # One visit; the challenge retry is left to check() and fires only on
        # a challenge - see test_classify for what it does with each result.
        assert install.check_options == [{"attempts": 1}], install.check_options
        assert install.saved[PROFILE]["consecutive_failures"] == 1


def test_weekly_policy_allows_the_next_attempt_after_seven_days():
    with _Install(_two_phones()) as install:
        install.config["automatic_fines_every_days"] = 7
        install.run_day(**{PROFILE: _clean_result()})
        install.saved[PROFILE]["checked_at"] = (
            datetime.now(timezone.utc) - timedelta(days=7, seconds=1)).isoformat()
        install.run_day(**{PROFILE: _clean_result()})
        assert install.order == [("site", PROFILE), ("site", PROFILE)], install.order


def test_daily_policy_prevents_retries_after_a_failure_for_24_hours():
    with _Install(_two_phones()) as install:
        install.config["automatic_fines_every_days"] = 1
        install.run_day(**{PROFILE: CheckResult(status=STATUS_ERROR, summary="timeout")})
        install.saved[PROFILE]["checked_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=23)).isoformat()
        install.run_day()
        assert len(install.order) == 1, install.order


def test_manual_only_fines_policy_still_checks_parking_permits():
    with _Install(_two_phones(), vehicles=[PLATE]) as install:
        install.config["automatic_fines_every_days"] = 0
        install.permits = {PLATE: _permit()}
        messages = install.run_day()
        assert install.order == [("permit", PLATE)], install.order
        assert len(messages) == 2
        assert PROFILE not in install.saved


def test_telegram_force_notify_bypasses_manual_only_policy():
    with _Install(_two_phones()) as install:
        install.config["automatic_fines_every_days"] = 0
        install.results = {PROFILE: _clean_result()}
        result = cli.cmd_check(cli.build_parser().parse_args([
            "check", "--profile", PROFILE, "--unattended", "--force-notify", "--no-challenge-retry",
        ]))
        assert result == 0
        assert install.order == [("site", PROFILE)], install.order
        assert len(install.sent) == 2


def test_weekly_policy_does_not_block_interactive_checks():
    with _Install(_two_phones()) as install:
        install.config["automatic_fines_every_days"] = 7
        install.run_day(**{PROFILE: _clean_result()})
        cli.cmd_check(cli.build_parser().parse_args(["check", "--profile", PROFILE]))
        assert len(install.order) == 2, install.order


MONDAY = datetime(2026, 10, 19, 9, 10, tzinfo=timezone(timedelta(hours=3)))


def test_fixed_weekday_is_due_on_monday_but_not_tuesday():
    with _Install(_two_phones()):
        assert state.weekday_check_due(PROFILE, 0, now=MONDAY)
        assert not state.weekday_check_due(PROFILE, 0, now=MONDAY + timedelta(days=1))


def test_real_state_preserves_automatic_date_when_a_manual_check_is_saved():
    with tempfile.TemporaryDirectory() as tmp, patch.object(state, "DATA_DIR", Path(tmp)), patch.object(state, "STATE_FILE", Path(tmp) / "state.json"), patch.object(state, "datetime", wraps=datetime) as clock:
        clock.now.return_value = MONDAY
        state.update_profile_state(PROFILE, status=STATUS_ERROR, automatic=True)
        automatic_date = state.get_profile_state(PROFILE)["last_automatic_check_at"]
        clock.now.return_value = MONDAY + timedelta(days=6)
        state.update_profile_state(PROFILE, status=STATUS_CLEAR, success=True)
        assert state.get_profile_state(PROFILE)["last_automatic_check_at"] == automatic_date
        assert not state.weekday_check_due(PROFILE, 0, now=MONDAY)
        assert state.weekday_check_due(PROFILE, 0, now=MONDAY + timedelta(days=7))


def test_monday_failure_is_not_retried_until_the_next_monday():
    with _Install(_two_phones()) as install, patch.object(state, "datetime", wraps=datetime) as clock:
        clock.now.return_value = MONDAY
        install.config.update(automatic_fines_every_days=7, automatic_fines_weekday=0)
        install.run_day(**{PROFILE: CheckResult(status=STATUS_ERROR, summary="timeout")})
        install.run_day()
        assert install.order == [("site", PROFILE)], install.order
        assert install.saved[PROFILE]["last_automatic_check_at"] == MONDAY.isoformat()
        assert state.weekday_check_due(PROFILE, 0, now=MONDAY + timedelta(days=7))
        # One visit; the challenge retry is left to check() and fires only on
        # a challenge - see test_classify for what it does with each result.
        assert install.check_options == [{"attempts": 1}], install.check_options


def test_existing_cadence_clears_the_weekly_policy_and_restores_retries():
    """The way back from "check less often" - without it the key was one-way.

    An interval of any size pins each run to attempts=1 and keeps later
    triggers away after a failure, so only the absent value gives the
    scheduled task's spare triggers and the immediate retry back. "off" is not it: that means manual only.
    """
    with _Install(_two_phones()) as install, patch.object(state, "datetime", wraps=datetime) as clock:
        clock.now.return_value = MONDAY
        install.config.update(automatic_fines_every_days=7, automatic_fines_weekday=0)
        # cmd_config writes through state.save_config; without this stub the
        # test would rewrite the config.json of whoever is running it.
        install._patch(state, "save_config", lambda cfg: install.config.update(cfg))

        with contextlib.redirect_stdout(io.StringIO()):
            assert cli.cmd_config(cli.build_parser().parse_args(
                ["config", "--fines-every-days", "existing"])) == 0
        assert install.config["automatic_fines_every_days"] is None
        assert install.config["automatic_fines_weekday"] is None

        # Tuesday: the weekday gate is gone, and no attempt cap is imposed.
        clock.now.return_value = MONDAY + timedelta(days=1)
        install.run_day(**{PROFILE: _clean_result()})
        assert install.order == [("site", PROFILE)], install.order
        assert install.check_options == [{}], install.check_options


def test_existing_cadence_is_reported_as_the_schedule_with_retries():
    with _Install(_two_phones()) as install:
        install.config.update(automatic_fines_every_days=None, automatic_fines_weekday=None)
        install._patch(state, "save_config", lambda cfg: install.config.update(cfg))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_config(cli.build_parser().parse_args(["config"]))
        assert "existing schedule with retries" in out.getvalue(), out.getvalue()


def test_manual_checks_do_not_shift_the_monday_appointment():
    with _Install(_two_phones()) as install, patch.object(state, "datetime", wraps=datetime) as clock:
        install.config.update(automatic_fines_every_days=7, automatic_fines_weekday=0)
        clock.now.return_value = MONDAY
        install.run_day(**{PROFILE: _clean_result()})
        original_automatic = install.saved[PROFILE]["last_automatic_check_at"]
        clock.now.return_value = MONDAY + timedelta(days=6)
        install.results = {PROFILE: _clean_result()}
        cli.cmd_check(cli.build_parser().parse_args([
            "check", "--profile", PROFILE, "--unattended", "--force-notify",
        ]))
        assert install.saved[PROFILE]["last_automatic_check_at"] == original_automatic
        assert state.weekday_check_due(PROFILE, 0, now=MONDAY + timedelta(days=7))


def test_monday_appointment_is_not_skipped_after_a_recent_manual_check():
    with _Install(_two_phones()) as install, patch.object(state, "datetime", wraps=datetime) as clock:
        install.config.update(automatic_fines_every_days=7, automatic_fines_weekday=0)
        clock.now.return_value = MONDAY
        install._patch(state, "hours_since_success", lambda p: 1)
        install.results = {PROFILE: _clean_result()}
        cli.cmd_check(cli.build_parser().parse_args([
            "check", "--profile", PROFILE, "--unattended", "--if-stale", "12",
        ]))
        assert install.order == [("site", PROFILE)], install.order


def test_non_monday_scheduled_runs_still_check_parking_permits():
    with _Install(_two_phones(), vehicles=[PLATE]) as install, patch.object(state, "datetime", wraps=datetime) as clock:
        install.config.update(automatic_fines_every_days=7, automatic_fines_weekday=0)
        clock.now.return_value = MONDAY + timedelta(days=1)
        install.permits = {PLATE: _permit()}
        install.run_day()
        assert install.order == [("permit", PLATE)], install.order


def test_fines_retry_task_never_sends_permit_messages():
    with _Install(_two_phones(), vehicles=[PLATE]) as install:
        install.results = {PROFILE: _clean_result()}
        for _ in range(3):
            result = cli.cmd_check(cli.build_parser().parse_args([
                "check", "--all", "--unattended", "--skip-permits",
            ]))
            assert result == 0
        assert install.order == [("site", PROFILE)] * 3, install.order
        assert not install.sent, install.sent

        # The separate daily task and explicit Telegram requests still report
        # the vehicle's answer regardless of the fines task's stale interval.
        install.permits = {PLATE: _permit()}
        result = cli.cmd_permits(cli.build_parser().parse_args(["permits"]))
        assert result == 0
        assert len(install.sent) == 2, install.sent


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"  FAIL {name}: {exc}")
    print("all tests passed" if not failures else f"{failures} test(s) failed")
    sys.exit(1 if failures else 0)
