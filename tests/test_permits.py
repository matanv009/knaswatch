"""Disabled parking permit lookups against the open data.gov.il dataset.

The property every one of these tests circles: the dataset lists the vehicles
that *have* a permit, so "no rows" is an answer and "no answer" is not. Every
way the query can fail - a timeout, a rejected filter, a renamed column, rows
about somebody else's car - produces an empty or useless record list, and each
one of them read carelessly would announce the exact opposite of the truth.

Nothing here touches the network: every reply is handed in.
"""

import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from knaswatch import permits  # noqa: E402
from knaswatch.__main__ import _should_notify_permit  # noqa: E402
from knaswatch.logging_setup import redact  # noqa: E402
from knaswatch.notify import broadcast_household, format_permit  # noqa: E402
from knaswatch.permits import (  # noqa: E402
    STATUS_ERROR,
    STATUS_NO_PERMIT,
    STATUS_PERMIT,
    check_permit,
    mask_plate,
    state_key,
)
from knaswatch.validate import is_plausible_plate  # noqa: E402
from knaswatch.vault import Recipient  # noqa: E402

PLATE = "4701479"
OTHER_PLATE = "67050703"


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Client:
    """Stands in for httpx, and records what it was asked."""

    def __init__(self, reply):
        self.reply = reply
        self.params = None

    def get(self, url, params=None, timeout=None):
        self.url = url
        self.params = params
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _rows(*records):
    return _Response({"success": True, "result": {"records": list(records)}})


def _row(plate, issued=20240910, permit_type=1):
    return {
        "_id": 1,
        permits.PLATE_FIELD: int(plate),
        permits.ISSUED_FIELD: issued,
        "SUG TAV": permit_type,
    }


# --- the two answers --------------------------------------------------------

def test_a_listed_vehicle_has_a_permit():
    result = check_permit(PLATE, _Client(_rows(_row(PLATE))))
    assert result.status == STATUS_PERMIT, result
    assert result.ok
    assert result.issued_on == "10/09/2024", result.issued_on


def test_an_unlisted_vehicle_has_no_permit():
    result = check_permit(PLATE, _Client(_rows()))
    assert result.status == STATUS_NO_PERMIT, result
    assert result.ok


def test_the_plate_is_asked_for_as_a_number():
    """The column is numeric, so a quoted plate matches nothing at all."""
    client = _Client(_rows(_row(PLATE)))
    check_permit(PLATE, client)
    assert client.params["filters"] == '{"MISPAR RECHEV": 4701479}', client.params
    assert client.params["resource_id"] == permits.RESOURCE_ID


def test_a_leading_zero_is_still_the_same_vehicle():
    result = check_permit("0" + PLATE, _Client(_rows(_row(PLATE))))
    assert result.status == STATUS_PERMIT, result


def test_a_plate_returned_as_a_float_is_still_the_same_vehicle():
    """'numeric' is a float type in CKAN; str() on it would read 4701479.0 as a
    different, longer number."""
    row = _row(PLATE)
    row[permits.PLATE_FIELD] = 4701479.0
    result = check_permit(PLATE, _Client(_rows(row)))
    assert result.status == STATUS_PERMIT, result


# --- everything that must not be read as "no permit" ------------------------

def test_a_row_about_another_vehicle_is_never_read_as_a_permit():
    """The tool has already reported one person's result under another's name
    once. A row only ever speaks for the plate it names."""
    result = check_permit(PLATE, _Client(_rows(_row(OTHER_PLATE))))
    assert result.status == STATUS_ERROR, result
    assert not result.ok


def test_a_rejected_query_is_an_error_not_an_all_clear():
    """What a renamed column or a retired resource id looks like."""
    reply = _Response({"success": False, "error": {"message": "field not found"}})
    result = check_permit(PLATE, _Client(reply))
    assert result.status == STATUS_ERROR, result


def test_an_unreachable_dataset_is_an_error():
    result = check_permit(PLATE, _Client(httpx.ConnectError("no route to host")))
    assert result.status == STATUS_ERROR, result
    assert result.retryable


def test_a_server_error_page_is_an_error():
    result = check_permit(PLATE, _Client(_Response("<html>502</html>", status_code=502)))
    assert result.status == STATUS_ERROR, result


def test_a_reply_that_is_not_json_is_an_error():
    result = check_permit(PLATE, _Client(_Response(ValueError("not json"))))
    assert result.status == STATUS_ERROR, result


def test_a_reply_without_records_is_an_error():
    reply = _Response({"success": True, "result": {}})
    result = check_permit(PLATE, _Client(reply))
    assert result.status == STATUS_ERROR, result


def test_something_that_is_not_a_vehicle_number_never_reaches_the_network():
    client = _Client(_rows())
    result = check_permit("", client)
    assert result.status == STATUS_ERROR, result
    assert not result.retryable
    assert client.params is None, "an empty plate was still sent to data.gov.il"


# --- what gets written down -------------------------------------------------

def test_the_log_never_carries_the_whole_plate():
    line = redact(f"Vehicle {mask_plate(PLATE)}: has a disabled parking permit.")
    assert PLATE not in line
    assert line.endswith("479: has a disabled parking permit.")


def test_a_masked_plate_survives_redaction_intact():
    """Masking to three digits, not seven: the redactor blanks runs of 7+ digits,
    so a full plate written to the log would come out unreadable anyway - and a
    log that cannot tell one car from another is no use."""
    assert redact(mask_plate(PLATE)) == mask_plate(PLATE) == "****479"
    assert redact(mask_plate(OTHER_PLATE)) == "*****703"


def test_two_vehicles_never_share_a_state_key():
    assert state_key(PLATE) != state_key(OTHER_PLATE)
    assert state_key(PLATE) == state_key(" 470-1479 ")


def test_the_state_key_holds_no_vehicle_number():
    key = state_key(PLATE)
    assert PLATE not in key
    assert key.startswith("vehicle::")


def test_the_english_summary_carries_no_number():
    """`summary` is what state.json stores, and that file holds no identifying
    numbers."""
    for reply in (_rows(_row(PLATE)), _rows()):
        result = check_permit(PLATE, _Client(reply))
        assert PLATE not in result.summary, result.summary


# --- the message ------------------------------------------------------------

def test_the_message_names_the_vehicle_and_says_it_has_a_permit():
    text = format_permit(check_permit(PLATE, _Client(_rows(_row(PLATE)))))
    assert PLATE in text
    assert "יש תג נכה" in text


def test_the_message_says_plainly_when_there_is_no_permit():
    text = format_permit(check_permit(PLATE, _Client(_rows())))
    assert PLATE in text
    assert "אין תג נכה" in text


def test_a_failed_lookup_is_never_worded_like_an_answer():
    text = format_permit(check_permit(PLATE, _Client(httpx.ConnectError("down"))))
    assert "אין תג נכה" not in text, text
    assert "יש תג נכה" not in text, text
    assert "נכשלה" in text


def test_the_message_escapes_what_it_interpolates():
    result = check_permit(PLATE, _Client(_rows()))
    result.plate = "47<i>0"
    text = format_permit(result)
    assert "<i>" not in text, text
    assert "&lt;i&gt;" in text, text


# --- who hears about it -----------------------------------------------------

def test_only_a_household_recipient_hears_about_a_car():
    """Somebody narrowed to one person's fines was given the smallest scope on
    offer; a car they were never told about is not part of it."""
    sent = []
    everyone = Recipient(chat_id="1", label="me", profiles=())
    one_person = Recipient(chat_id="2", label="Barak", profiles=("Dad",))

    original = sys.modules["knaswatch.notify"].send_to_chat
    sys.modules["knaswatch.notify"].send_to_chat = (
        lambda token, chat_id, text: sent.append(chat_id)
    )
    try:
        failed = broadcast_household("t", [everyone, one_person], "hello")
    finally:
        sys.modules["knaswatch.notify"].send_to_chat = original

    assert sent == ["1"], sent
    assert failed == []


# --- when a message is sent -------------------------------------------------

def test_both_answers_are_always_reported():
    """The ask was a message either way, unlike fines - where an unchanged
    result is not news."""
    for status in (STATUS_PERMIT, STATUS_NO_PERMIT):
        result = permits.PermitResult(plate=PLATE, status=status, summary="x")
        previous = {"status": status, "summary": "x", "consecutive_failures": 0}
        assert _should_notify_permit(result, previous, force=False)


def test_a_first_failure_stays_quiet_and_a_second_one_does_not():
    result = permits.PermitResult(plate=PLATE, status=STATUS_ERROR, summary="x")
    assert not _should_notify_permit(result, {}, force=False)
    assert _should_notify_permit(result, {"consecutive_failures": 1}, force=False)
    assert _should_notify_permit(result, {}, force=True)


# --- what counts as a vehicle number ----------------------------------------

def test_plate_shapes():
    assert is_plausible_plate(PLATE)
    assert is_plausible_plate(OTHER_PLATE)
    assert is_plausible_plate("50096"), "five digits is a real plate in this dataset"
    assert is_plausible_plate("470-14-79")
    assert not is_plausible_plate("1234")
    assert not is_plausible_plate("123456789")
    assert not is_plausible_plate("")
    assert not is_plausible_plate("no")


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
