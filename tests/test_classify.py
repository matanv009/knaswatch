"""Classification tests using payloads captured from the live site.

The critical property: a clean record and a wrong ID/licence pair must never be
confused. Reporting a mismatch as "no fines" would be a silent false all-clear.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import knaswatch.checker as checker  # noqa: E402
from knaswatch.checker import (  # noqa: E402
    CHALLENGE_RETRY_GAP,
    STATUS_CHALLENGE,
    STATUS_CLEAR,
    STATUS_ERROR,
    STATUS_FINES,
    CheckResult,
    _classify,
    _ResponseCollector,
    check,
)


def collector_with(submit, basket=None):
    c = _ResponseCollector()
    c.submit = submit
    c.basket = basket or []
    return c


def test_clean_record_is_clear():
    """Captured live: identification recognised, nothing owed."""
    payload = {
        "warnings": [],
        "inputsErrors": [],
        "errors": ["חייב לא זוהה במערכת / לזיהוי זה אין תיקים פתוחים"],
        "success": False,
    }
    result = _classify(collector_with(payload))
    assert result.status == STATUS_CLEAR, result
    assert result.summary == "no fines found", result


def test_mismatched_details_is_rejection_not_clear():
    """Captured live with a checksum-valid but unreal ID."""
    payload = {
        "warnings": [],
        "inputsErrors": [],
        "errors": ["אין התאמה בין מס. זהות ורישיון נהיגה או תיק מרכז"],
        "success": False,
    }
    result = _classify(collector_with(payload))
    assert result.status == STATUS_ERROR, result
    # The flag, not the wording, is what stops the retry loop re-submitting
    # numbers the site has already rejected.
    assert result.retryable is False, result


def test_mismatch_wins_over_no_debt_wording():
    """If both ever appear, the safe reading is rejection, never an all-clear."""
    payload = {
        "warnings": [],
        "inputsErrors": [],
        "errors": ["אין התאמה בין מס. זהות ורישיון נהיגה", "אין תיקים פתוחים"],
        "success": False,
    }
    result = _classify(collector_with(payload))
    assert result.status == STATUS_ERROR, result


def test_unknown_error_still_fails_loudly():
    payload = {"warnings": [], "inputsErrors": [], "errors": ["תקלה זמנית"], "success": False}
    result = _classify(collector_with(payload))
    assert result.status == STATUS_ERROR, result
    # An unrecognised error might be transient, so it stays worth retrying.
    assert result.retryable is True, result


def test_retry_loop_stops_on_non_retryable_results():
    """The loop must decide from the flag, never from message wording - a
    reworded or translated summary used to silently re-enable retrying."""
    rejected = CheckResult(status=STATUS_ERROR, summary="anything at all",
                           retryable=False)
    transient = CheckResult(status=STATUS_ERROR, summary="anything at all")

    assert rejected.ok is False and rejected.retryable is False
    assert (rejected.ok or not rejected.retryable) is True, "must stop retrying"
    assert (transient.ok or not transient.retryable) is False, "must keep retrying"


def test_challenge_is_not_retried_by_the_fast_backoff():
    """A challenge does get a second attempt, but minutes later and from
    check(); the seconds-apart backoff must still leave it alone."""
    challenge = CheckResult(status=STATUS_CHALLENGE, summary="captcha",
                            retryable=False)
    assert (challenge.ok or not challenge.retryable) is True


def test_success_with_no_basket_is_error_not_clear():
    """A site change must never be able to look like good news."""
    result = _classify(collector_with({"success": True, "errors": [], "warnings": []}))
    assert result.status == STATUS_ERROR, result


def test_fines_are_reported():
    submit = {"success": True, "errors": [], "warnings": []}
    basket = [{"items": [{"description": "דוח מהירות", "sum": 250.0}]}]
    result = _classify(collector_with(submit, basket))
    assert result.status == STATUS_FINES, result
    assert result.total_amount == 250.0, result


# --- the CAPTCHA retry -------------------------------------------------------
#
# A challenge is a per-attempt coin flip, so one more attempt after a long pause
# usually clears it. The properties that matter: the second attempt is a fresh
# visit, the pause is long, an interactive run never waits it out, and a
# challenge that survives the retry is still reported honestly.


class _Runs:
    """Stands in for _run_once, handing out one prepared result per call."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, credentials, *, headless, interactive, profile):
        self.calls.append(profile)
        return self.results[min(len(self.calls), len(self.results)) - 1]


def _challenge():
    return CheckResult(status=STATUS_CHALLENGE, summary="captcha",
                       retryable=False)


def _clear():
    return CheckResult(status=STATUS_CLEAR, summary="no fines found")


def _check(runs, interactive=False, **kw):
    """Run check() with _run_once faked and every sleep recorded, not taken."""
    slept = []
    original = checker._run_once
    checker._run_once = runs
    try:
        result = check(credentials=None, profile="מתן", interactive=interactive,
                       sleep=slept.append, **kw)
    finally:
        checker._run_once = original
    return result, slept


def test_a_challenge_is_retried_once_and_a_clean_second_attempt_wins():
    runs = _Runs(_challenge(), _clear())
    result, slept = _check(runs)
    assert result.status == STATUS_CLEAR, result
    assert len(runs.calls) == 2, runs.calls
    assert len(slept) == 1, slept


def test_the_retry_waits_a_long_randomised_gap():
    """Not a tight loop: pressing the site again at once changes nothing."""
    low, high = CHALLENGE_RETRY_GAP
    assert low >= 10 * 60, "a retry this soon is the hammering we rejected"
    runs = _Runs(_challenge(), _clear())
    _, slept = _check(runs)
    assert low <= slept[0] <= high, slept
    assert low != high, "a fixed gap makes the pair of visits a signature"


def test_a_challenge_on_both_attempts_is_reported_as_a_challenge():
    """Silence would be worse than the nuisance message: the fines went
    unchecked, and only the message says so."""
    runs = _Runs(_challenge(), _challenge())
    result, slept = _check(runs)
    assert result.status == STATUS_CHALLENGE, result
    assert len(runs.calls) == 2, runs.calls
    assert len(slept) == 1, slept


def test_an_interactive_run_is_never_left_waiting():
    """The person has already been shown the challenge and asked to answer it;
    twenty minutes in front of a closed browser is not a better outcome."""
    runs = _Runs(_challenge(), _clear())
    result, slept = _check(runs, interactive=True)
    assert result.status == STATUS_CHALLENGE, result
    assert len(runs.calls) == 1, runs.calls
    assert slept == [], slept


def test_a_clean_first_attempt_costs_nothing():
    runs = _Runs(_clear())
    result, slept = _check(runs)
    assert result.status == STATUS_CLEAR, result
    assert len(runs.calls) == 1, runs.calls
    assert slept == [], slept


def test_wrong_numbers_are_not_retried_by_the_challenge_loop():
    """Only a challenge earns the long pause. A mismatch is a settled answer."""
    rejected = CheckResult(status=STATUS_ERROR, summary="no match",
                           retryable=False)
    runs = _Runs(rejected, _clear())
    result, slept = _check(runs)
    assert result.status == STATUS_ERROR, result
    assert len(runs.calls) == 1, runs.calls
    assert slept == [], slept


def test_a_cadence_run_still_retries_a_challenge_once():
    """attempts=1 is what a weekly or N-day cadence passes.

    Before, the cadence also zeroed the challenge retry, so a single refusal
    on the one Monday visit lost the week - and the person restarted their
    router to get a fresh address and ran it by hand.
    """
    runs = _Runs(_challenge(), _clear())
    result, slept = _check(runs, attempts=1)
    assert result.status == STATUS_CLEAR, result
    assert len(runs.calls) == 2, runs.calls
    assert len(slept) == 1, slept


def test_a_cadence_run_does_not_retry_a_failed_connection():
    """The exception is the challenge alone: a connection error is one visit."""
    failed = CheckResult(status=STATUS_ERROR, summary="connection timed out")
    runs = _Runs(failed, _clear())
    result, slept = _check(runs, attempts=1)
    assert result.status == STATUS_ERROR, result
    assert len(runs.calls) == 1, runs.calls
    assert slept == [], slept


def test_the_retry_can_be_switched_off():
    runs = _Runs(_challenge(), _clear())
    result, slept = _check(runs, challenge_retries=0)
    assert result.status == STATUS_CHALLENGE, result
    assert len(runs.calls) == 1, runs.calls
    assert slept == [], slept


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
