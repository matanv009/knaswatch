"""Disabled parking permit (תג נכה) lookups, against the open government dataset.

The Ministry of Transport publishes every vehicle that carries a permit as a
CKAN datastore on data.gov.il, so this check needs no browser, no reCAPTCHA
token and no identifying number beyond the plate itself - it is a plain HTTP
query against a public table. That is exactly why a run does it *first*: the
fines site can answer with a CAPTCHA, or refuse to open a browser at all, and
neither of those may be allowed to take the permit answers down with it.

The one rule that matters here: a lookup that did not get a usable answer is an
error, never "no permit". The dataset is a list of vehicles that *have* one, so
every failure mode - a timeout, a renamed column, a rejected query - produces an
empty record list, and an empty record list read carelessly says the opposite of
the truth.
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Optional

import httpx

from .validate import normalize_digits

log = logging.getLogger("knaswatch")

# The human-readable page, for messages. The API below serves the same table.
DATASET_URL = (
    "https://data.gov.il/he/datasets/ministry_of_transport/rechev-tag-nachim/"
    "c8b9f9c8-4612-4068-934f-d4acd2e3c06e"
)
API_URL = "https://data.gov.il/api/3/action/datastore_search"
RESOURCE_ID = "c8b9f9c8-4612-4068-934f-d4acd2e3c06e"

# The dataset's own column names: transliterated Hebrew, with a space in them.
PLATE_FIELD = "MISPAR RECHEV"
ISSUED_FIELD = "TAARICH HAFAKAT TAG"

TIMEOUT = 20.0

STATUS_PERMIT = "permit"
STATUS_NO_PERMIT = "no-permit"
STATUS_ERROR = "error"

# How many rows to ask for. One is all that should exist; a handful is asked for
# so that a duplicated row is visible rather than silently truncated.
LIMIT = 5


def mask_plate(plate: str) -> str:
    """A plate with only its last three digits showing.

    Everything this tool writes down - the log file, state.json - gets the mask.
    The full number lives in the credential vault and in the Telegram message
    the user asked for, and nowhere else. Three digits are enough to tell one
    household car from another while reading a log.
    """
    digits = normalize_digits(plate)
    if len(digits) <= 3:
        return digits
    return "*" * (len(digits) - 3) + digits[-3:]


def state_key(plate: str) -> str:
    """The name this vehicle's results are filed under in state.json.

    A hash, because state.json is a file and holds no identifying numbers, and
    because the mask above is not unique - two cars can share their last three
    digits, and one overwriting the other's record would skip a real check. The
    '::' prefix cannot collide with a profile nickname; is_valid_profile_name
    rejects those outright.
    """
    digest = hashlib.sha256(normalize_digits(plate).encode("utf-8")).hexdigest()
    return f"vehicle::{digest[:12]}"


@dataclass
class PermitResult:
    plate: str
    status: str
    # English for the console and the log file, which on Windows print Hebrew
    # back to front; Hebrew for Telegram, which does not. Same split as the
    # fines checker. The English half deliberately carries no plate number -
    # it is what gets written to state.json.
    summary: str
    summary_he: str = ""
    issued_on: str = ""
    detail: str = ""
    retryable: bool = True

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_PERMIT, STATUS_NO_PERMIT)

    @property
    def masked_plate(self) -> str:
        return mask_plate(self.plate)


def _as_number(plate: str) -> Optional[int]:
    digits = normalize_digits(plate)
    return int(digits) if digits else None


def _record_plate(record: dict) -> Optional[int]:
    """The plate a returned row is actually about.

    The column is typed 'numeric', so it arrives as a JSON number; a float would
    turn into '4701479.0' and strip down to a different number entirely, which
    is why it is normalised through int() rather than str().
    """
    raw = record.get(PLATE_FIELD)
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    if isinstance(raw, int):
        return raw
    return _as_number(str(raw))


def _issue_date(record: dict) -> str:
    """The permit's issue date as dd/mm/yyyy, or "" if it is not a date."""
    raw = record.get(ISSUED_FIELD)
    if isinstance(raw, float):
        raw = int(raw)
    digits = normalize_digits(str(raw)) if raw is not None else ""
    if len(digits) != 8:
        return ""
    year, month, day = digits[:4], digits[4:6], digits[6:]
    if not ("1900" < year < "2200" and "01" <= month <= "12" and "01" <= day <= "31"):
        return ""
    return f"{day}/{month}/{year}"


def _error(plate: str, detail: str, retryable: bool = True) -> PermitResult:
    return PermitResult(
        plate=plate,
        status=STATUS_ERROR,
        summary="the permit check did not get an answer",
        summary_he="בדיקת תג הנכה לא קיבלה תשובה מהאתר",
        detail=detail,
        retryable=retryable,
    )


def _fetch(plate_number: int, client=None) -> dict:
    """Ask the datastore for this one plate. Raises httpx.HTTPError, or ValueError
    if the reply is not the JSON envelope the API documents."""
    params = {
        "resource_id": RESOURCE_ID,
        "filters": json.dumps({PLATE_FIELD: plate_number}),
        "limit": LIMIT,
    }
    getter = client.get if client is not None else httpx.get
    response = getter(API_URL, params=params, timeout=TIMEOUT)

    if response.status_code != 200:
        raise ValueError(f"data.gov.il answered {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise ValueError("data.gov.il answered with something that is not JSON") from None
    if not isinstance(payload, dict) or not payload.get("success"):
        # A renamed column or a retired resource id lands here. It must not be
        # mistaken for "this car has no permit".
        raise ValueError(f"the dataset query was rejected: {str(payload)[:200]}")
    return payload


def check_permit(plate: str, client=None) -> PermitResult:
    """Look one plate up in the disabled parking permit dataset.

    `client` is for the tests; left alone, the module calls httpx directly.
    """
    plate = normalize_digits(plate)
    number = _as_number(plate)
    if number is None:
        return _error(plate, "that is not a vehicle number", retryable=False)

    try:
        payload = _fetch(number, client)
    except httpx.HTTPError as exc:
        return _error(plate, f"could not reach data.gov.il: {exc}")
    except ValueError as exc:
        return _error(plate, str(exc))

    records = (payload.get("result") or {}).get("records")
    if not isinstance(records, list):
        return _error(plate, "the dataset reply had no records in it")

    # The filter is applied by the server, and checked again here. The tool has
    # already reported one person's result under another person's name once;
    # a row is only allowed to speak for the plate it actually names.
    mine = [r for r in records if isinstance(r, dict) and _record_plate(r) == number]
    if records and not mine:
        return _error(
            plate,
            f"the dataset returned {len(records)} row(s) for a different vehicle",
        )

    if not mine:
        return PermitResult(
            plate=plate,
            status=STATUS_NO_PERMIT,
            summary="does not have a disabled parking permit",
            summary_he=f"לרכב מספר {plate} אין תג נכה",
        )

    issued = _issue_date(mine[0])
    return PermitResult(
        plate=plate,
        status=STATUS_PERMIT,
        summary="has a disabled parking permit",
        summary_he=f"לרכב מספר {plate} יש תג נכה",
        issued_on=issued,
        detail=f"permit issued {issued}" if issued else "",
    )


__all__ = [
    "DATASET_URL",
    "PermitResult",
    "STATUS_ERROR",
    "STATUS_NO_PERMIT",
    "STATUS_PERMIT",
    "check_permit",
    "mask_plate",
    "state_key",
]
