"""KnasWatch command line.

Identifying numbers are only ever read through getpass (hidden input) and handed
straight to the OS credential vault. They are never accepted as command line
arguments, because those are visible to any other process on the machine.
"""

import argparse
import getpass
import random
import secrets
import shutil
import sys
import time

from . import INVOCATION, __version__
from .checker import (
    STATUS_CHALLENGE,
    STATUS_CLEAR,
    STATUS_ERROR,
    STATUS_FINES,
    browser_profile_dir,
    check,
)
from .logging_setup import close_log_file, file_log, setup_logging
from .notify import (
    NotifyError,
    broadcast,
    broadcast_household,
    format_permit,
    format_result,
    pair_chat,
    send_message,
    send_to_chat,
)
from .permits import check_permit, mask_plate
from .validate import (
    is_plausible_license,
    is_plausible_plate,
    is_valid_israeli_id,
    is_valid_profile_name,
    normalize_digits,
)
from . import permits
from . import schedule as scheduler
from . import state, vault

log = None  # set in main()

FAILURES_BEFORE_ALERT = 2

# Typed in full to confirm an uninstall. A y/n prompt is one stray keystroke away
# from deleting numbers that are only stored in one place.
UNINSTALL_WORD = "UNINSTALL"

# How long to wait between people in the same run, in seconds. Several identity
# documents submitted from one machine seconds apart is a burst no household
# produces; a few minutes apart is simply two people who both drive. The gap is
# kept short when somebody is watching the window, because they are waiting for
# it - the unattended nightly run is the one that has to look unhurried.
GAP_UNATTENDED = (120.0, 420.0)
GAP_INTERACTIVE = (15.0, 45.0)


def _profile_gap_seconds(interactive: bool) -> float:
    low, high = GAP_INTERACTIVE if interactive else GAP_UNATTENDED
    return random.uniform(low, high)


BAD_ID = "That is not a valid Israeli ID number (check digit failed)."
BAD_LICENCE = "A driver's licence number is up to 7 digits."


def _prompt_secret(label: str, validator, error_message: str) -> str:
    while True:
        value = normalize_digits(getpass.getpass(f"{label} (hidden): "))
        if validator(value):
            return value
        print(f"  ! {error_message}")


def _pick_profile(action: str) -> str:
    """Choose one person from a numbered list, or return "" if nothing was chosen.

    Nicknames are usually real Hebrew names, and Hebrew cannot be typed into a
    Windows console at all - so every command that asked for one by typing was
    unusable on the machine it was meant to run on. A number always works.
    """
    profiles = state.list_profiles()
    if not profiles:
        print(f"No profiles configured yet. Run:  {INVOCATION} setup")
        return ""

    print(f"\nWhich person do you want to {action}?")
    for index, name in enumerate(profiles, 1):
        print(f"    {index}. {name}")
    answer = input(f"  Choose 1-{len(profiles)} (anything else cancels): ").strip()

    if not answer.isdigit() or not 1 <= int(answer) <= len(profiles):
        print("  Cancelled; nothing was changed.")
        return ""
    return profiles[int(answer) - 1]


def cmd_add_profile(args) -> int:
    if sys.platform == "win32":
        print("Tip: a nickname written in Hebrew comes out back to front in this")
        print("window, so plain letters (Barak, Dad, Mum) are easier to live with.")
    name = args.name or input("Profile nickname (e.g. Dad, Mum, me): ").strip()
    if not is_valid_profile_name(name):
        print("Invalid nickname.")
        return 1

    print(f"\nEntering details for '{name}'. Typing is hidden and nothing is written to disk.")
    id_number = _prompt_secret("  ID number", is_valid_israeli_id, BAD_ID)
    licence = _prompt_secret("  Driver's licence number", is_plausible_license,
                             BAD_LICENCE)

    vault.save_credentials(name, id_number, licence)
    state.add_profile(name)
    print(f"\n  Stored in the OS credential vault ({vault.vault_backend_name()}).")
    print(f"  Profile '{name}' is ready.")
    return 0


def _pick_vehicle(action: str) -> str:
    """Choose one watched vehicle from a numbered list, or "" if nothing was chosen.

    The full number is shown here because that is how a person knows which car
    is which, and this is a prompt on the owner's own screen rather than
    something written down - the log file and state.json only get the mask.
    """
    plates = vault.load_vehicles()
    if not plates:
        print(f"No vehicles are being watched yet. Run:  {INVOCATION} add-vehicle")
        return ""

    print(f"\nWhich vehicle do you want to {action}?")
    for index, plate in enumerate(plates, 1):
        print(f"    {index}. {plate}")
    answer = input(f"  Choose 1-{len(plates)} (anything else cancels): ").strip()

    if not answer.isdigit() or not 1 <= int(answer) <= len(plates):
        print("  Cancelled; nothing was changed.")
        return ""
    return plates[int(answer) - 1]


def cmd_add_vehicle(args) -> int:
    """Start watching one more vehicle's disabled parking permit.

    The number is typed in rather than passed as an argument, like every other
    identifying number here: command lines are visible to any other process on
    the machine, and they end up in the shell's history.
    """
    plates = vault.load_vehicles()
    plate = normalize_digits(input("Vehicle registration number: "))

    if not is_plausible_plate(plate):
        print("  ! An Israeli vehicle number is 5 to 8 digits.")
        return 1
    if plate in plates:
        print(f"  Vehicle {plate} is already being watched.")
        return 0

    vault.save_vehicles(plates + [plate])
    print(f"\n  Stored in the OS credential vault ({vault.vault_backend_name()}).")
    print(f"  Vehicle {plate} is now checked for a disabled parking permit "
          "on every run.")
    return 0


def cmd_remove_vehicle(args) -> int:
    plate = _pick_vehicle("stop watching")
    if not plate:
        return 1

    vault.save_vehicles([p for p in vault.load_vehicles() if p != plate])
    state.reset_profile(permits.state_key(plate))

    remaining = vault.load_vehicles()
    print(f"\n  Stopped watching vehicle {plate}.")
    print(f"  Still watched: {', '.join(remaining) if remaining else 'no vehicles'}")
    return 0


def cmd_recipients(args) -> int:
    if vault.load_telegram() is None:
        print(f"Telegram is not configured. Run:  {INVOCATION} telegram")
        return 1

    recipients = vault.load_recipients()
    print("Alert recipients:")
    for recipient in recipients:
        print(f"  - {recipient.describe()}")
    print("\n'all profiles' means this person is told about everyone.")
    return 0


def cmd_add_recipient(args) -> int:
    config = vault.load_telegram()
    if config is None:
        print(f"Telegram is not configured. Run:  {INVOCATION} telegram")
        return 1

    profiles = state.list_profiles()
    for name in args.profile or []:
        if name not in profiles:
            print(f"No profile named '{name}'. Known profiles: {', '.join(profiles)}")
            return 1

    label = args.label or input("Name for this recipient (e.g. Mum): ").strip()
    if not label:
        print("A name is required.")
        return 1
    if any(r.label == label for r in vault.load_recipients()):
        print(f"A recipient called '{label}' already exists.")
        return 1

    print(f"\n{label} must first open Telegram and press Start on the bot.")
    print("Then have them send this code to the bot:")
    code = f"{secrets.randbelow(1_000_000):06d}"
    print(f"\n      {code}\n")
    print("Waiting up to 2 minutes for the code...")

    try:
        found = pair_chat(config.token, code)
    except NotifyError as exc:
        print(f"  ! {exc}")
        return 1
    if found is None:
        print("  ! The code did not arrive. Nothing was changed.")
        return 1
    if not found.is_private:
        print(f"  ! That code came from '{found.description}', which is a "
              f"{found.chat_type} chat.")
        print("    Every member would see the fine details, so it was not added. "
              "Ask them to send the code from a private chat with the bot.")
        return 1

    chat_id, description = found.chat_id, found.description
    recipients = vault.load_recipients()
    if any(r.chat_id == chat_id for r in recipients):
        print(f"  ! That Telegram account already receives alerts.")
        return 1

    recipients.append(
        vault.Recipient(chat_id=chat_id, label=label, profiles=tuple(args.profile or ()))
    )
    vault.save_recipients(recipients)
    print(f"  Linked to: {description}")

    try:
        send_to_chat(config.token, chat_id,
                     f"✅ <b>KnasWatch</b> - {label}, ההתראות יגיעו לכאן מעכשיו.")
    except NotifyError as exc:
        print(f"  ! Saved, but the test message failed: {exc}")
        return 1

    print(f"  Test message sent. {recipients[-1].describe()}")
    return 0


def cmd_test_notify(args) -> int:
    """Prove delivery works without visiting the government site.

    Useful because a check that finds nothing is silent by design, so there is
    otherwise no way to tell "notifications work" from "nothing to report".
    """
    config = vault.load_telegram()
    if config is None:
        print(f"Telegram is not configured. Run:  {INVOCATION} telegram")
        return 1

    text = "🔔 <b>KnasWatch</b> - בדיקת התראות. אם ההודעה הגיעה, הכול מחובר."

    # Deliberately not broadcast(): that skips recipients whose scope does not
    # match the profile being reported, and a connection test must reach
    # everyone. Reporting a skipped recipient as "sent" hid a real failure once.
    failures = 0
    for recipient in vault.load_recipients():
        try:
            send_to_chat(config.token, recipient.chat_id, text)
        except NotifyError as exc:
            failures += 1
            print(f"  ! failed for {recipient.label}: {exc}")
            continue
        print(f"  sent to {recipient.describe()}")

    return 1 if failures else 0


def cmd_remove_recipient(args) -> int:
    recipients = vault.load_recipients()
    if not recipients:
        print("Telegram is not configured.")
        return 1

    remaining = [r for r in recipients if args.name not in (r.label, r.chat_id)]
    if len(remaining) == len(recipients):
        print(f"No recipient called '{args.name}'. "
              f"Known: {', '.join(r.label for r in recipients)}")
        return 1
    if not remaining:
        print("That is the only recipient; removing it would leave nobody to alert.")
        print(f"Use '{INVOCATION} telegram' to reconfigure instead.")
        return 1

    vault.save_recipients(remaining)
    print(f"Removed '{args.name}'. Alerts now go to: "
          f"{', '.join(r.label for r in remaining)}")
    return 0


def _retarget_recipients(old: str, new=None) -> None:
    """Keep recipient routing in step with a renamed or deleted profile.

    On deletion, a recipient scoped only to that profile is dropped rather than
    left with an empty profile list - an empty list means "every profile", so
    leaving it would silently widen what that person is told about.
    """
    try:
        recipients = vault.load_recipients()
    except vault.VaultError:
        return
    if not recipients:
        return

    updated, dropped = [], []
    for recipient in recipients:
        if not recipient.profiles or old not in recipient.profiles:
            updated.append(recipient)
            continue
        profiles = tuple(p for p in recipient.profiles if p != old)
        if new:
            profiles += (new,)
        if profiles:
            updated.append(recipient._replace(profiles=profiles))
        else:
            dropped.append(recipient.label)

    if updated == recipients:
        return
    if not updated:
        print("  ! Every recipient was scoped only to that profile; "
              "leaving recipients untouched so alerts are not lost.")
        return

    vault.save_recipients(updated)
    for label in dropped:
        print(f"  Removed recipient '{label}' - they were only subscribed to '{old}'.")


def cmd_rename_profile(args) -> int:
    profiles = state.list_profiles()
    old = args.old or _pick_profile("rename")
    if not old:
        return 1
    if old not in profiles:
        print(f"No profile named '{old}'. Known profiles: {', '.join(profiles) or 'none'}")
        return 1

    new = args.new or input("New nickname: ").strip()
    if not is_valid_profile_name(new):
        print("Invalid nickname.")
        return 1
    if new == old:
        print("That is already the nickname.")
        return 0
    if new in profiles:
        print(f"A profile named '{new}' already exists.")
        return 1

    credentials = vault.load_credentials(old)
    if credentials is None:
        print(f"Profile '{old}' has no stored numbers; add it again instead.")
        return 1

    # Write the new vault entry before deleting the old one: if anything fails
    # in between, the numbers still exist under one name or the other.
    vault.save_credentials(new, credentials.id_number, credentials.license_number)
    state.rename_profile(old, new)
    vault.delete_credentials(old)
    _retarget_recipients(old, new)
    print(f"Renamed '{old}' to '{new}'. Stored numbers and history were kept.")
    return 0


def cmd_config(args) -> int:
    config = state.load_config()
    changed = False
    if args.toggle_all_clear:
        config["notify_all_clear"] = not config.get("notify_all_clear", False)
        changed = True
    elif args.all_clear is not None:
        config["notify_all_clear"] = args.all_clear == "on"
        changed = True
    cadence = getattr(args, "fines_every_days", None)
    if cadence is not None:
        # "existing" puts the key back to None, which is the only value that
        # restores the full retries and the day's spare triggers: every
        # interval, 1 included, caps each due run at one visit, plus one
        # delayed retry if reCAPTCHA refuses it. Until this choice
        # existed the key could be set from the CLI but never cleared again,
        # so a one-word answer to "check less often" was a one-way door.
        config["automatic_fines_every_days"] = (
            None if cadence == "existing"
            else 0 if cadence == "off"
            else int(cadence)
        )
        config["automatic_fines_weekday"] = None
        changed = True
    weekday = getattr(args, "fines_weekday", None)
    if weekday is not None:
        config["automatic_fines_every_days"] = 7
        config["automatic_fines_weekday"] = state.WEEKDAYS.index(weekday)
        changed = True
    if changed:
        state.save_config(config)

    on = config.get("notify_all_clear", False)
    print("Settings")
    print(f"  Daily 'all clear' message : {'on' if on else 'off'}")
    print("    on  - a message every day, so silence means something is broken")
    print("    off - messages only when fines appear or a check fails")
    interval = config.get("automatic_fines_every_days")
    description = ("existing schedule with retries" if interval is None else
                   "off (Telegram buttons only)" if interval == 0 else
                   f"one attempt per person every {interval} day(s), "
                   "retried once only if the CAPTCHA refuses it")
    weekday = config.get("automatic_fines_weekday")
    if interval and weekday is not None:
        description = (f"one attempt per person every {state.WEEKDAYS[weekday].capitalize()}, "
                       "retried once only if the CAPTCHA refuses it")
    print(f"  Automatic fines checks   : {description}")
    print("    Parking permit scheduling and manual check buttons are unchanged.")
    return 0


def cmd_change_numbers(args) -> int:
    """Correct the stored ID or licence number for one person.

    Wrong numbers are not a rare accident: they are hidden while being typed,
    two people's are entered one after the other, and the site answers a mixed
    pair with a flat "no match" rather than saying which of the two is wrong.
    Before this existed the only way out was to delete the person and add them
    again, which also threw away their alert routing.
    """
    name = args.name or _pick_profile("correct")
    if not name:
        return 1
    if name not in state.list_profiles():
        print(f"No profile named '{name}'.")
        return 1

    stored = vault.load_credentials(name)
    if stored is None:
        print(f"Profile '{name}' has no stored numbers. Add it again with:  "
              f"{INVOCATION} add-profile")
        return 1

    change_id, change_licence = args.id, args.licence
    if not (change_id or change_licence):
        print(f"\nWhat needs correcting for '{name}'?")
        print("    1. The ID number")
        print("    2. The driver's licence number")
        print("    3. Both")
        answer = input("  Choose 1-3 (anything else cancels): ").strip()
        if answer not in ("1", "2", "3"):
            print("  Cancelled; nothing was changed.")
            return 1
        change_id, change_licence = answer in ("1", "3"), answer in ("2", "3")

    print("\nTyping is hidden, and nothing is written to disk.")
    id_number = (_prompt_secret("  New ID number", is_valid_israeli_id, BAD_ID)
                 if change_id else stored.id_number)
    licence = (_prompt_secret("  New driver's licence number", is_plausible_license,
                              BAD_LICENCE)
               if change_licence else stored.license_number)

    if (id_number, licence) == (stored.id_number, stored.license_number):
        print(f"\nThat is what was already stored for '{name}'; nothing was changed.")
        return 0

    vault.save_credentials(name, id_number, licence)
    # The recorded history belongs to the old numbers - which, when this command
    # is used, may well have been somebody else's. Keeping it would let
    # --if-stale skip the first run with the corrected numbers, and would compare
    # the next result against a fingerprint that describes a different person.
    state.reset_profile(name)

    changed = " and ".join(
        part for part, wanted in (("ID number", change_id),
                                  ("licence number", change_licence)) if wanted
    )
    print(f"\n  Updated the {changed} for '{name}' in the credential vault.")
    print("  Their previous results were cleared, so the next check starts fresh.")
    print(f"  Run one now with:  {INVOCATION} check --all")
    return 0


def cmd_remove_profile(args) -> int:
    """Delete one person, leaving the rest of the installation alone."""
    name = args.name or _pick_profile("remove")
    if not name:
        return 1
    if name not in state.list_profiles():
        print(f"No profile named '{name}'.")
        return 1

    if not args.yes:
        print(f"\nThis deletes '{name}': their ID and licence numbers, their "
              "results,")
        print("and their saved browser session. Everyone else is left untouched.")
        if input(f"  Type the word yes to delete '{name}': ").strip().lower() != "yes":
            print("  Cancelled; nothing was deleted.")
            return 1

    vault.delete_credentials(name)
    state.remove_profile(name)
    _retarget_recipients(name)
    # Their browser profile holds the cookies from their own visits to the site;
    # leaving it behind would keep identifying traffic on the machine for a
    # person the user has just asked to be forgotten.
    shutil.rmtree(browser_profile_dir(name), ignore_errors=True)

    remaining = state.list_profiles()
    print(f"\n  Deleted '{name}' and everything stored for them.")
    print(f"  Still watched: {', '.join(remaining) if remaining else 'nobody'}")
    return 0


def cmd_uninstall(args) -> int:
    """Undo the whole installation: every number, setting, result and schedule.

    What is deleted lives in three places - the OS credential vault, the data
    directory and the Windows task scheduler - so "delete the folder" was never
    enough, and there was no way for somebody to take their identifying numbers
    back off a machine short of hunting through Credential Manager by hand.
    """
    profiles = state.list_profiles()
    vehicles = vault.load_vehicles()
    configured = vault.load_telegram() is not None

    print("Uninstall KnasWatch\n")
    print("This permanently deletes:")
    print(f"  - the stored ID and licence numbers for {len(profiles)} person(s)"
          + (f": {', '.join(profiles)}" if profiles else ""))
    if vehicles:
        print(f"  - the {len(vehicles)} stored vehicle number(s)")
    print("  - the Telegram bot token and the list of who gets alerts "
          f"({'configured' if configured else 'not configured'})")
    if sys.platform == "win32":
        print(f"  - the daily scheduled task ({scheduler.task_status()})")
    print(f"  - everything under {state.DATA_DIR},")
    print("    including the saved browser sessions and the log")
    print("\nIt does not delete this folder, and it does not delete the bot you")
    print("made in Telegram - message @BotFather and /deletebot for that.")

    if not args.yes:
        if input(f"\n  Type {UNINSTALL_WORD} to confirm: ").strip() != UNINSTALL_WORD:
            print("  Cancelled; nothing was deleted.")
            return 1

    problems = []

    # The scheduled task goes first. It runs whether or not anybody is watching,
    # and a run that started mid-uninstall would write config and state files
    # back out behind us.
    if sys.platform == "win32":
        scheduler.delete_listener_task()
        scheduler.delete_task()
        status = scheduler.task_status()
        if status != "not scheduled":
            problems.append(f"the scheduled task is still there ({status})")

    for name in profiles:
        try:
            vault.delete_credentials(name)
        except vault.VaultError as exc:
            problems.append(f"the numbers for '{name}' are still in the vault: {exc}")
    try:
        vault.delete_vehicles()
    except vault.VaultError as exc:
        problems.append(f"the vehicle numbers are still in the vault: {exc}")
    try:
        vault.delete_telegram()
    except vault.VaultError as exc:
        problems.append(f"the Telegram settings are still in the vault: {exc}")

    # Windows will not delete a file that is still open, and the log file is one
    # this process is holding itself.
    close_log_file()
    try:
        shutil.rmtree(state.DATA_DIR)
    except FileNotFoundError:
        pass
    except OSError as exc:
        problems.append(f"{state.DATA_DIR} could not be deleted: {exc}")

    if problems:
        print("\n  ! Everything else was deleted, but not these:")
        for problem in problems:
            print(f"      - {problem}")
        return 1

    print("\n  Done. Nothing KnasWatch stored is left on this computer.")
    print("  You can now delete this folder if you want the program gone too.")
    return 0


def cmd_telegram(args) -> int:
    print("Telegram setup")
    print("  1. Open Telegram, message @BotFather, send /newbot and follow the prompts.")
    print("  2. Paste the token it gives you below.\n")

    token = getpass.getpass("Bot token (hidden): ").strip()
    if not token or ":" not in token:
        print("That does not look like a bot token.")
        return 1

    chat_id = args.chat_id
    if not chat_id:
        # Pairing code: bot usernames are public, so anyone can message the bot.
        # Linking to "whoever wrote last" would let a stranger who messaged at
        # the wrong moment silently become the recipient of every notification.
        # Only the chat that echoes this code back is accepted.
        code = f"{secrets.randbelow(1_000_000):06d}"
        print("\nTo link YOUR Telegram (and not someone who happened to message")
        print("the bot), send this code to your bot now, as a message:")
        print(f"\n      {code}\n")
        print("Waiting up to 2 minutes for the code...")
        try:
            found = pair_chat(token, code)
        except NotifyError as exc:
            print(f"  ! {exc}")
            return 1
        if found is None:
            print("  ! The code did not arrive. Run this again and send the code "
                  "from your phone.")
            return 1
        if not found.is_private:
            print(f"  ! That code came from '{found.description}', which is a "
                  f"{found.chat_type} chat.")
            print("    Everyone in it would see the fine details, so it was not "
                  "linked. Send the code from a private chat with the bot.")
            return 1
        chat_id, description = found.chat_id, found.description
        print(f"  Linked to: {description}")

    config = vault.TelegramConfig(token=token, chat_id=str(chat_id))
    try:
        send_message(config, "✅ <b>KnasWatch</b> connected successfully.")
    except NotifyError as exc:
        print(f"  ! Test message failed: {exc}")
        return 1

    # Keep anyone already receiving alerts. Saving without the recipient list
    # used to drop every extra recipient silently, because a missing list is
    # read back as "just the owner".
    existing = vault.load_recipients()
    recipients = [r for r in existing if r.chat_id != str(chat_id)]
    recipients.insert(0, vault.Recipient(chat_id=str(chat_id), label="me", profiles=()))

    vault.save_telegram(token, str(chat_id), recipients)
    print("  Test message sent and settings stored in the credential vault.")
    if len(recipients) > 1:
        others = ", ".join(r.label for r in recipients[1:])
        print(f"  Still sending alerts to: {others}")
    return 0


def cmd_setup(args) -> int:
    print(f"KnasWatch {__version__} - first time setup\n")
    print("Your ID and licence numbers are stored only in the operating system's")
    print("credential vault. They are never written to a file, so nothing sensitive")
    print("can end up in this folder or in a git commit.\n")

    if cmd_add_profile(argparse.Namespace(name=None)) != 0:
        return 1

    while input("\nAdd another person? [y/N]: ").strip().lower() == "y":
        if cmd_add_profile(argparse.Namespace(name=None)) != 0:
            return 1

    print()
    if input("Set up Telegram notifications now? [Y/n]: ").strip().lower() != "n":
        cmd_telegram(argparse.Namespace(chat_id=None))

    print()
    if input("Schedule the daily check now? [Y/n]: ").strip().lower() != "n":
        cmd_schedule(argparse.Namespace(at="09:00"))

    print(f"\nSetup complete. Run a check now with:  {INVOCATION} check --all")
    return 0


def _should_notify(profile: str, result, previous: dict, force: bool) -> bool:
    if force:
        return True

    if result.status == STATUS_FINES:
        return result.fingerprint() != previous.get("fingerprint")

    if result.status == STATUS_CLEAR:
        if previous.get("status") == STATUS_FINES:
            return True  # fines were paid or cancelled - worth knowing
        return state.load_config()["notify_all_clear"]

    # Every unsuccessful fines run must be visible, including the first one.
    # The checker has already exhausted its retries before returning here.
    return True


def _should_notify_permit(result, previous: dict, force: bool) -> bool:
    """Every answered permit lookup is reported, whether or not it changed.

    Different from fines on purpose. A fine is news and an unchanged answer is
    not, so `_should_notify` stays quiet; a permit check is a daily confirmation
    that was asked for in both directions - "has a permit" and "does not" are
    equally the thing the reader wanted to see. Only failures are held back, and
    only until they repeat, exactly as they are for a profile.
    """
    if force or result.ok:
        return True
    return previous.get("consecutive_failures", 0) + 1 >= FAILURES_BEFORE_ALERT


def _check_vehicles(telegram, recipients, *, if_stale=None, force=False) -> int:
    """Look up every watched vehicle's disabled parking permit and report it.

    Returns the exit code contribution: non-zero if a lookup failed or a message
    could not be delivered.
    """
    plates = vault.load_vehicles()
    if not plates:
        return 0

    exit_code = 0
    for plate in plates:
        key = permits.state_key(plate)
        # The log file and state.json only ever see the masked number; see
        # permits.mask_plate.
        masked = mask_plate(plate)

        if if_stale is not None:
            age = state.hours_since_success(key)
            if age is not None and age < if_stale:
                log.info("Skipping vehicle %s - checked %.1fh ago.", masked, age)
                continue

        log.info("Checking vehicle %s...", masked)
        result = check_permit(plate)
        previous = state.get_profile_state(key)

        if result.ok:
            failures = 0
            log.info("Vehicle %s: %s.", masked, result.summary)
        else:
            failures = previous.get("consecutive_failures", 0) + 1
            log.error("Vehicle %s: %s.", masked, result.summary)
            file_log.info("Vehicle %s: %s | %s", masked, result.summary, result.detail)
            exit_code = 1

        notified = True
        if _should_notify_permit(result, previous, force):
            if telegram is None:
                log.warning("Telegram is not configured; skipping notification.")
            else:
                wanted = [r for r in recipients if r.wants_vehicles()]
                if not wanted:
                    log.warning("No recipient is subscribed to the household's vehicles.")
                else:
                    failed = broadcast_household(
                        telegram.token, recipients, format_permit(result)
                    )
                    delivered = len(wanted) - len(failed)
                    log.info("Permit result for %s sent to %d of %d recipient(s).",
                             masked, delivered, len(wanted))
                    if failed:
                        exit_code = 1
                    notified = delivered > 0

        # An undelivered answer is not a finished check: leaving success unset
        # keeps --if-stale from skipping the vehicle on the next run, which is
        # what gives the message a second chance to be sent.
        state.update_profile_state(
            key,
            status=result.status,
            summary=result.summary,
            failures=failures,
            success=result.ok and notified,
        )

    return exit_code


def cmd_permits(args) -> int:
    """Check the watched vehicles' permits without touching the fines site."""
    plates = vault.load_vehicles()
    if not plates:
        print(f"No vehicles are being watched. Run:  {INVOCATION} add-vehicle")
        return 1
    return _check_vehicles(
        vault.load_telegram(), vault.load_recipients(),
        if_stale=args.if_stale, force=True,
    )


def cmd_check(args) -> int:
    profiles = state.list_profiles() if args.all else [args.profile]
    profiles = [p for p in profiles if p]

    telegram = vault.load_telegram()
    recipients = vault.load_recipients()

    # The permit lookups go first, and deliberately so. They are plain HTTP
    # against an open dataset, so no CAPTCHA stands in front of them; run after
    # the browser work instead, a challenge - or a Chrome that will not start -
    # would take the permit answers down with it, and they never needed to be.
    exit_code = 0
    if args.all and not getattr(args, "skip_permits", False):
        exit_code = _check_vehicles(telegram, recipients, if_stale=args.if_stale,
                                    force=args.force_notify)

    if not profiles:
        print(f"No profiles configured. Run:  {INVOCATION} setup")
        return exit_code or 1

    visited = False  # whether this run has already been to the site
    # A scheduled run has nobody sitting in front of it, so it must not stop and
    # wait for a CAPTCHA to be answered.
    interactive = not args.unattended
    config = state.load_config()
    interval = config.get("automatic_fines_every_days")
    weekday = config.get("automatic_fines_weekday")
    # Telegram requests use force_notify, so they always remain available.
    automatic = args.unattended and not args.force_notify and interval is not None

    for profile in profiles:
        if automatic:
            if interval == 0:
                log.info("Skipping %s - automatic fines checks are off.", profile)
                continue
            if weekday is not None:
                if not state.weekday_check_due(profile, weekday):
                    log.info("Skipping %s - not due for the weekly %s check.",
                             profile, state.WEEKDAYS[weekday])
                    continue
            else:
                age = state.hours_since_check(profile)
                if age is not None and age < interval * 24:
                    log.info("Skipping %s - attempted %.1fh ago; next automatic attempt "
                             "is after %d days, including after a failure.", profile, age, interval)
                    continue
        credentials = vault.load_credentials(profile)
        if credentials is None:
            log.error("Profile '%s' has no stored numbers; re-add it.", profile)
            exit_code = 1
            continue

        # Skip a profile that already succeeded recently. This is what lets the
        # day hold several scheduled attempts as CAPTCHA insurance while still
        # touching the site about once a day - and rare contact is precisely what
        # keeps reCAPTCHA from challenging us in the first place.
        if args.if_stale is not None and not (automatic and weekday is not None):
            age = state.hours_since_success(profile)
            if age is not None and age < args.if_stale:
                log.info("Skipping %s - checked %.1fh ago.", profile, age)
                continue

        # Only after the skip above: a profile that was skipped never touched the
        # site, so there is nothing to space this one out from.
        if visited:
            gap = _profile_gap_seconds(interactive)
            log.info("Waiting %.0fs before the next person.", gap)
            time.sleep(gap)

        log.info("Checking %s...", profile)
        options = {"headless": args.headless, "interactive": interactive}
        if automatic:
            # One visit per due run: a failed connection gets no second attempt
            # from this run, and later triggers inside the interval stay away.
            # A CAPTCHA challenge is the one exception and keeps its single
            # delayed retry. A refusal is a coin flip on that visit, not a
            # verdict on the person - and without the retry one refusal cost
            # the whole interval, which is what had people restarting their
            # router to get a fresh address and running the check by hand.
            options.update(attempts=1)
        if getattr(args, "no_challenge_retry", False):
            options["challenge_retries"] = 0
        result = check(credentials, profile, **options)
        visited = True
        previous = state.get_profile_state(profile)

        if result.status in (STATUS_ERROR, STATUS_CHALLENGE):
            failures = previous.get("consecutive_failures", 0) + 1
            log.error("%s: %s", profile, result.summary)
            # The detail is usually the site's own wording, which is Hebrew, and
            # a Windows console prints Hebrew back to front. It belongs in the
            # log file, where it can be read.
            file_log.info("%s: %s | %s", profile, result.summary, result.detail)
            exit_code = 1
        else:
            failures = 0
            log.info("%s: %s", profile, result.summary)

        should_notify = _should_notify(profile, result, previous, args.force_notify)

        # Notify BEFORE recording the fingerprint. The fingerprint is what marks
        # a result as already reported, so writing it first would mean a failed
        # send is never retried: the next run would see an unchanged fingerprint
        # and stay silent about fines the user was never told about.
        notified = True
        if should_notify:
            if telegram is None:
                log.warning("Telegram is not configured; skipping notification.")
            else:
                wanted = [r for r in recipients if r.wants(profile)]
                if not wanted:
                    log.warning("No recipient is subscribed to %s.", profile)
                else:
                    failed = broadcast(
                        telegram.token, recipients, profile, format_result(profile, result)
                    )
                    delivered = len(wanted) - len(failed)
                    log.info("Notification for %s sent to %d of %d recipient(s).",
                             profile, delivered, len(wanted))
                    if failed:
                        exit_code = 1
                    # Only a total failure blocks the fingerprint; if at least
                    # one person heard, the result counts as reported.
                    notified = delivered > 0

        if not notified:
            log.warning("Keeping the previous fingerprint for %s so the alert is "
                        "retried on the next run.", profile)

        state.update_profile_state(
            profile,
            status=result.status,
            fingerprint=(result.fingerprint() if result.ok and notified
                         else previous.get("fingerprint")),
            summary=result.summary,
            failures=failures,
            success=result.ok,
            **({"automatic": True} if automatic and weekday is not None else {}),
        )

    return exit_code


def cmd_status(args) -> int:
    profiles = state.list_profiles()
    print(f"KnasWatch {__version__}")
    print(f"  Credential vault : {vault.vault_backend_name()}")
    print(f"  Data folder      : {state.DATA_DIR}")
    print(f"  Telegram         : {'configured' if vault.load_telegram() else 'not configured'}")
    if sys.platform == "win32":
        print(f"  Scheduled task   : {scheduler.task_status()}")

    saved = state.load_state()

    if profiles:
        print("\n  Profiles:")
        for profile in profiles:
            info = saved.get(profile, {})
            checked = info.get("checked_at", "never")
            summary = info.get("summary", "-")
            print(f"    {profile:<20} {checked:<28} {summary}")

    plates = vault.load_vehicles()
    if plates:
        print("\n  Vehicles (disabled parking permit):")
        for plate in plates:
            info = saved.get(permits.state_key(plate), {})
            checked = info.get("checked_at", "never")
            summary = info.get("summary", "-")
            print(f"    {plate:<20} {checked:<28} {summary}")

    if not profiles:
        print(f"\n  No profiles yet. Run:  {INVOCATION} setup")
    return 0


def cmd_schedule(args) -> int:
    try:
        name = scheduler.create_task(args.at)
    except RuntimeError as exc:
        print(f"  ! {exc}")
        return 1
    print(f"  Scheduled task '{name}' created; it runs daily at {args.at}.")
    print("  Missed fines checks run at the next login.")
    print("  Parking permits run separately at 09:00, with no missed-start catch-up.")
    return 0


def cmd_unschedule(args) -> int:
    scheduler.delete_task()
    print("  Scheduled fines and parking permit tasks removed.")
    return 0


def cmd_bot(args) -> int:
    from .bot import listen
    listen(announce=args.announce)
    return 0


def cmd_bot_install(args) -> int:
    if vault.load_telegram() is None:
        print("Configure Telegram first: knaswatch.bat telegram")
        return 1
    # Report the mechanism create_listener_task actually used. Windows refuses
    # to register a logon-trigger task on some accounts, and the fallback is a
    # Startup entry with no RestartOnFailure behind it - a weaker promise than
    # "installed and started", which this used to print either way.
    installed = scheduler.create_listener_task()
    print(f"Telegram listener started, installed as: {installed}")
    if installed == scheduler.LISTENER_TASK_NAME:
        print("  It starts at Windows login, and restarts by itself if it stops.")
    else:
        print("  Windows would not register a scheduled task for this account, so")
        print("  the listener runs from your Startup folder instead. It comes back")
        print("  at every login, but nothing restarts it if it stops in between.")
        print("  To get that, run this command again from an administrator prompt.")
    print("Send /menu to your bot for the check buttons.")
    return 0


def cmd_bot_stop(args) -> int:
    scheduler.delete_listener_task()
    print("Telegram listener stopped and removed from Windows startup.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knaswatch",
        description="Daily check for Israeli traffic fines (ecom.gov.il) and "
                    "disabled parking permits (data.gov.il).",
    )
    parser.add_argument("--verbose", action="store_true", help="verbose logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="first time setup wizard").set_defaults(func=cmd_setup)

    p = sub.add_parser("check", help="run a check now")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true", help="check every profile")
    group.add_argument("--profile", help="check one profile by nickname")
    p.add_argument("--headless", action="store_true",
                   help="hide the browser window (the site almost always answers "
                        "a hidden browser with a CAPTCHA, so this rarely works)")
    p.add_argument("--unattended", action="store_true",
                   help="never wait for a CAPTCHA to be answered; used by the scheduled task")
    p.add_argument("--force-notify", action="store_true",
                   help="send a notification even if nothing changed")
    p.add_argument("--no-challenge-retry", action="store_true",
                   help="report a CAPTCHA immediately instead of retrying much later")
    p.add_argument("--skip-permits", action="store_true",
                   help="check fines only; automatic permits have their own 09:00 task")
    p.add_argument("--if-stale", type=float, metavar="HOURS", default=None,
                   help="skip a profile that already succeeded within HOURS; lets the "
                        "day hold spare attempts without extra visits to the site")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("add-profile", help="add a person")
    p.add_argument("name", nargs="?")
    p.set_defaults(func=cmd_add_profile)

    p = sub.add_parser("permits",
                       help="check the watched vehicles for a disabled parking permit")
    p.add_argument("--if-stale", type=float, metavar="HOURS", default=None,
                   help="skip a vehicle that was already checked within HOURS")
    p.set_defaults(func=cmd_permits)

    sub.add_parser("add-vehicle",
                   help="watch another vehicle's disabled parking permit").set_defaults(
        func=cmd_add_vehicle)

    sub.add_parser("remove-vehicle", help="stop watching a vehicle").set_defaults(
        func=cmd_remove_vehicle)

    sub.add_parser("recipients", help="list who receives alerts").set_defaults(
        func=cmd_recipients)

    p = sub.add_parser("add-recipient", help="send alerts to another person's Telegram")
    p.add_argument("--label", help="name for this recipient")
    p.add_argument("--profile", action="append",
                   help="only alert them about this profile (repeatable; "
                        "omit for every profile)")
    p.set_defaults(func=cmd_add_recipient)

    sub.add_parser("test-notify", help="send a test message to every recipient").set_defaults(
        func=cmd_test_notify)

    p = sub.add_parser("remove-recipient", help="stop sending alerts to someone")
    p.add_argument("name", help="their label or chat id")
    p.set_defaults(func=cmd_remove_recipient)

    p = sub.add_parser("rename-profile", help="change a person's nickname")
    p.add_argument("old", nargs="?")
    p.add_argument("new", nargs="?")
    p.set_defaults(func=cmd_rename_profile)

    p = sub.add_parser("config", help="show or change settings")
    p.add_argument("--all-clear", choices=["on", "off"],
                   help="send a message every day even when nothing was found")
    p.add_argument("--toggle-all-clear", action="store_true",
                   help="flip the daily all-clear message on or off")
    frequency = p.add_mutually_exclusive_group()
    frequency.add_argument("--fines-every-days",
                   choices=["off", "1", "3", "7", "existing"],
                   help="automatic fines check interval, including after failures; "
                        "off keeps manual checks only; existing hands the pacing back "
                        "to the scheduled task and restores its retries")
    frequency.add_argument("--fines-weekday", choices=state.WEEKDAYS,
                           help="one automatic fines attempt on this weekday each week")
    p.set_defaults(func=cmd_config)

    p = sub.add_parser("change-numbers",
                       help="correct a person's stored ID or licence number")
    p.add_argument("name", nargs="?")
    p.add_argument("--id", action="store_true", help="change the ID number")
    p.add_argument("--licence", "--license", dest="licence", action="store_true",
                   help="change the driver's licence number")
    p.set_defaults(func=cmd_change_numbers)

    p = sub.add_parser("remove-profile", help="delete a person and their stored numbers")
    p.add_argument("name", nargs="?")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(func=cmd_remove_profile)

    p = sub.add_parser("uninstall",
                       help="delete every number, setting and result on this computer")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("telegram", help="configure Telegram notifications")
    p.add_argument("--chat-id", help="set the chat id manually")
    p.set_defaults(func=cmd_telegram)

    sub.add_parser("status", help="show configuration and last results").set_defaults(func=cmd_status)

    p = sub.add_parser("schedule", help="create the daily scheduled task (Windows)")
    p.add_argument("--at", default="09:00", help="time of day, HH:MM (default 09:00)")
    p.set_defaults(func=cmd_schedule)

    sub.add_parser("unschedule", help="remove the scheduled task").set_defaults(func=cmd_unschedule)

    p = sub.add_parser("bot", help="listen for check commands from paired Telegram chats")
    p.add_argument("--announce", action="store_true", help="send the check menu to paired recipients")
    p.set_defaults(func=cmd_bot)
    sub.add_parser("bot-install", help="start Telegram controls and enable them at Windows login").set_defaults(func=cmd_bot_install)
    sub.add_parser("bot-stop", help="stop Telegram controls and remove their startup task").set_defaults(func=cmd_bot_stop)

    return parser


def main(argv=None) -> int:
    global log
    args = build_parser().parse_args(argv)
    log = setup_logging(verbose=args.verbose)

    try:
        from .locking import AlreadyRunning, process_lock
        if args.command in ("check", "permits", "uninstall"):
            with process_lock("check-run"):
                return args.func(args)
        if args.command in ("telegram", "add-recipient", "setup"):
            # Pairing and the listener both consume getUpdates. Refuse to race
            # rather than letting the listener swallow a fresh pairing code.
            with process_lock("telegram-listener"):
                return args.func(args)
        return args.func(args)
    except AlreadyRunning as exc:
        log.warning("%s. For Telegram pairing, stop the listener with bot-stop first.", exc)
        return 3
    except vault.VaultError as exc:
        print(f"  ! {exc}")
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 130
    except Exception:
        # Last resort, and specifically for the scheduled run: pythonw.exe has
        # no console and no stderr, so an unhandled exception there prints its
        # traceback into nothing at all. The only evidence left is a task that
        # exited 1 and a log file that stops mid-sentence - which is the least
        # useful thing this tool can do. Anything reaching here gets written
        # down first. The traceback is redacted like every other record.
        log.exception("The run stopped on an unexpected error.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
