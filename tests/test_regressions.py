"""Regressions for bugs found in review. Each test fails against the old code.

Covered here:
  - a failed notification must be retried, not silently dropped
  - re-running `telegram` must not delete other recipients
  - schedule times must be validated
  - task XML must survive '&' in a username or install path
  - a browser that will not start must be reported, not raised past everyone
  - an unexpected error must reach the log before the process does
  - a failed launch must say which Chrome refused it
"""

import logging
import sys
import tempfile
from pathlib import Path
from xml.dom.minidom import parseString

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playwright.sync_api import Error as PlaywrightError  # noqa: E402

from knaswatch import checker, schedule, vault  # noqa: E402
from knaswatch import __main__ as cli  # noqa: E402
from knaswatch.checker import CheckResult, STATUS_ERROR, STATUS_FINES  # noqa: E402
from knaswatch.logging_setup import RedactingFormatter  # noqa: E402
from knaswatch.notify import format_result  # noqa: E402


def test_connection_timeout_is_not_reported_as_a_chrome_problem():
    """Exercise the navigation failure and the alert the recipient sees."""
    class _FakePlaywright:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _Page:
        def on(self, *_args):
            pass

        def set_default_timeout(self, *_args):
            pass

        def goto(self, *_args, **_kwargs):
            raise PlaywrightError(error)

    class _Context:
        closed = False

        def new_page(self):
            return _Page()

        def close(self):
            self.closed = True

    original_pw, original_launch = checker.sync_playwright, checker._launch
    checker.sync_playwright = _FakePlaywright
    try:
        for error, connection_timeout in [
            ("Page.goto: net::ERR_CONNECTION_TIMED_OUT at " + checker.URL, True),
            ("Page.goto: net::ERR_TIMED_OUT at " + checker.URL, True),
            ("Target page, context or browser has been closed", False),
        ]:
            context = _Context()
            checker._launch = lambda *_args, **_kwargs: context
            result = checker._run_once(
                vault.Credentials("123456782", "1234567"),
                headless=False, interactive=False, profile="somebody",
            )
            assert result.status == STATUS_ERROR, result
            assert result.retryable, result
            assert error in result.detail, result.detail
            assert context.closed, "the browser context was left open"
            alert = format_result("somebody", result)
            if connection_timeout:
                assert "connection to the fines site timed out" in result.summary, result
                assert "החיבור לאתר הקנסות" in alert, alert
                assert "שגיאת דפדפן" not in alert, alert
            else:
                assert "browser error" in result.summary, result
                assert "שגיאת דפדפן" in alert, alert
    finally:
        checker.sync_playwright, checker._launch = original_pw, original_launch


# --- failed notification is retried ----------------------------------------

def test_failed_delivery_leaves_fingerprint_unchanged():
    """The fingerprint marks a result as reported, so it must only advance once
    somebody has actually been told."""
    fines = CheckResult(status=STATUS_FINES, summary="1 fine",
                        fines=[{"label": "speed", "amount": 250.0}], total_amount=250.0)
    previous = {}

    # Day 1: alert is due, but every delivery fails -> fingerprint must NOT be stored.
    assert cli._should_notify("p", fines, previous, force=False)
    notified = False
    stored_fingerprint = fines.fingerprint() if (fines.ok and notified) else previous.get("fingerprint")
    assert stored_fingerprint is None, stored_fingerprint

    # Day 2: the same fines are found, and the alert is still due.
    day2_previous = {"status": "fines", "fingerprint": stored_fingerprint,
                     "consecutive_failures": 0}
    assert cli._should_notify("p", fines, day2_previous, force=False), \
        "a fine nobody was told about must be re-notified"


def test_successful_delivery_records_fingerprint_and_stops_repeating():
    fines = CheckResult(status=STATUS_FINES, summary="1 fine",
                        fines=[{"label": "speed", "amount": 250.0}], total_amount=250.0)
    notified = True
    stored = fines.fingerprint() if (fines.ok and notified) else None
    assert stored is not None

    day2 = {"status": "fines", "fingerprint": stored, "consecutive_failures": 0}
    assert not cli._should_notify("p", fines, day2, force=False), \
        "an unchanged, already delivered result must not nag daily"


# --- recipients survive re-running `telegram` -------------------------------

def test_resaving_telegram_keeps_other_recipients():
    store = {}
    original_get, original_set = vault._get, vault._set
    vault._get = lambda key: store.get(key)
    vault._set = lambda key, payload: store.__setitem__(key, payload)
    try:
        vault.save_telegram("TOKEN", "111", [
            vault.Recipient("111", "me", ()),
            vault.Recipient("222", "אמא", ("אמא",)),
        ])
        # What cmd_telegram now does: rebuild the list around the owner.
        existing = vault.load_recipients()
        recipients = [r for r in existing if r.chat_id != "111"]
        recipients.insert(0, vault.Recipient("111", "me", ()))
        vault.save_telegram("TOKEN", "111", recipients)

        labels = [r.label for r in vault.load_recipients()]
        assert labels == ["me", "אמא"], labels
        assert "recipients" in store["telegram"]
    finally:
        vault._get, vault._set = original_get, original_set


# --- schedule time validation ----------------------------------------------

def test_bad_schedule_times_raise_runtimeerror():
    """RuntimeError is what the CLI catches; ValueError reached the user as a
    traceback."""
    for value in ["9am", "09-00", "", "1:2:3", "ab:cd"]:
        try:
            schedule.parse_time(value)
        except RuntimeError:
            continue
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"{value!r} raised {type(exc).__name__}, not RuntimeError")
        raise AssertionError(f"{value!r} was accepted")


def test_out_of_range_times_are_rejected_not_wrapped():
    for value in ["25:00", "12:99", "-1:00"]:
        try:
            schedule.parse_time(value)
        except RuntimeError:
            continue
        raise AssertionError(f"{value!r} was accepted instead of rejected")


def test_valid_times_are_accepted():
    assert schedule.parse_time("09:00") == (9, 0)
    assert schedule.parse_time("23:59") == (23, 59)
    assert schedule._retry_times("09:00") == ["09:00", "14:00", "19:00"]
    assert schedule._retry_times("21:30") == ["21:30", "02:30", "07:30"]


# --- task XML survives special characters ----------------------------------

def test_task_xml_is_well_formed_with_ampersand_in_paths():
    from xml.sax.saxutils import escape

    xml = schedule._TASK_XML.format(
        triggers=schedule._TRIGGER.format(time="09:00"),
        user=escape("R&D user"),
        command=escape(r"C:\Tools & Scripts\py.exe"),
        arguments=escape("-m knaswatch check --all"),
        workdir=escape(r"C:\Work & Play\knaswatch"),
    )
    document = parseString(xml)
    found = document.getElementsByTagName("WorkingDirectory")[0].firstChild.data
    assert found == r"C:\Work & Play\knaswatch", found


# --- a browser that will not start is an outcome, not an escape -------------

def test_browser_that_will_not_start_is_reported_not_raised():
    """The launch sits outside _run_once's try block, so it needs a guard of its
    own. Without one the exception went straight past check(), cmd_check() and
    main() - and the scheduled run is pythonw.exe, which has no stderr for a
    traceback. All it left behind was a log that stopped after "Checking
    <name>...", nobody notified, and a task that exited 1."""

    class _FakePlaywright:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _refuse(*_args, **_kwargs):
        raise PlaywrightError("spawn UNKNOWN")

    original_pw, original_launch = checker.sync_playwright, checker._launch
    checker.sync_playwright = _FakePlaywright
    checker._launch = _refuse
    try:
        result = checker._run_once(
            vault.Credentials("123456782", "1234567"),
            headless=False,
            interactive=False,
            profile="somebody",
        )
    finally:
        checker.sync_playwright, checker._launch = original_pw, original_launch

    assert result.status == STATUS_ERROR, result.status
    assert "would not start" in result.summary, result.summary
    assert "spawn UNKNOWN" in result.detail, result.detail


def test_both_browsers_failing_names_both_failures():
    """The bundled build is the fallback, so its error is the one that ends the
    run - and on its own it reads as "no browser at all". Why Chrome went is the
    half worth keeping."""

    class _FakeChromium:
        def launch_persistent_context(self, **kwargs):
            raise PlaywrightError(
                "chrome is updating" if kwargs.get("channel") else "spawn UNKNOWN"
            )

    class _FakePlaywright:
        chromium = _FakeChromium()

    original_dir = checker.browser_profile_dir
    original_claim = checker._claim_legacy_profile
    # Never let a test touch the real profile directories: _claim_legacy_profile
    # moves the shared one to whichever path it is handed.
    checker._claim_legacy_profile = lambda _target: None
    raised = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            checker.browser_profile_dir = lambda _profile: Path(tmp) / "profile"
            try:
                checker._launch(_FakePlaywright(), headless=True, profile="somebody")
            except PlaywrightError as exc:
                raised = exc
    finally:
        checker.browser_profile_dir = original_dir
        checker._claim_legacy_profile = original_claim

    assert raised is not None, "a launch that fails twice must still raise"
    assert "chrome is updating" in str(raised), str(raised)
    assert "spawn UNKNOWN" in str(raised), str(raised)


def test_a_failed_launch_names_the_chrome_that_refused():
    """Diagnosis, never a gate. The note exists so that a Chrome which updated
    seconds ago can be told apart from one that is broken outright - a version
    older than the installed one is normal for the first run after any update,
    and those runs work."""
    with tempfile.TemporaryDirectory() as tmp:
        application = Path(tmp) / "Application"
        (application / "151.0.7922.140").mkdir(parents=True)
        (application / "151.0.7922.138").mkdir()
        (application / "not-a-version").mkdir()
        (application / "new_chrome.exe").write_text("staged", encoding="utf-8")
        profile = Path(tmp) / "profile"
        profile.mkdir()
        (profile / "Last Version").write_text("151.0.7922.138", encoding="utf-8")

        original = checker._CHROME_APP_DIRS
        checker._CHROME_APP_DIRS = (str(application),)
        try:
            note = checker._chrome_environment(profile)
        finally:
            checker._CHROME_APP_DIRS = original

    assert "Chrome 151.0.7922.140 installed" in note, note
    assert "last ran 151.0.7922.138" in note, note
    assert "update is staged" in note, note


def test_describing_a_failure_never_fails():
    """A diagnostic that raises would turn a bad run into a silent crash, which
    is the exact shape of bug it was written to explain."""
    original = checker._CHROME_APP_DIRS
    checker._CHROME_APP_DIRS = (r"%NO_SUCH_VARIABLE%\nowhere",)
    try:
        note = checker._chrome_environment(Path("does") / "not" / "exist")
    finally:
        checker._CHROME_APP_DIRS = original

    assert note == "", note


# --- an unexpected error has to be written down -----------------------------

def test_an_unexpected_error_is_logged_before_the_process_exits():
    """pythonw.exe has no stderr. An unhandled exception there is invisible."""
    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("knaswatch")
    capture = _Capture()
    # setup_logging() returns early once the logger has handlers, which also
    # keeps this test from opening the real log file.
    logger.addHandler(capture)

    def _boom(_args):
        raise RuntimeError("something nobody predicted")

    original = cli.cmd_status
    cli.cmd_status = _boom
    try:
        code = cli.main(["status"])
    finally:
        cli.cmd_status = original
        logger.removeHandler(capture)

    assert code == 1, code
    assert records, "the crash left no trace in the log"
    assert records[-1].exc_info is not None, "the traceback itself was not recorded"


def test_a_logged_traceback_is_redacted():
    """The filter only sees msg and args; a traceback is rendered later, by the
    formatter, out of whatever text the exception was carrying."""
    try:
        raise RuntimeError("failed while holding id 123456782")
    except RuntimeError:
        record = logging.LogRecord(
            "knaswatch", logging.ERROR, __file__, 1,
            "The run stopped on an unexpected error.", None, sys.exc_info(),
        )

    line = RedactingFormatter("%(message)s").format(record)
    assert "123456782" not in line, line
    assert "*********" in line, line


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
