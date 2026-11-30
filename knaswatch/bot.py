"""Private Telegram controls. Checks still run locally, using the OS vault."""

import hashlib
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from . import state, vault
from .locking import process_lock
from .notify import API_BASE, NotifyError, _redact_token, send_to_chat

log = logging.getLogger("knaswatch")
POLL_SECONDS = 25


def api_call(token, method, payload):
    """Never allow an HTTP exception with a token-bearing URL into the log."""
    try:
        response = httpx.post(
            f"{API_BASE}/bot{token}/{method}", json=payload,
            timeout=POLL_SECONDS + 10,
        )
        if response.status_code != 200:
            raise NotifyError(f"Telegram {method} failed ({response.status_code}).")
        body = response.json()
        if not body.get("ok"):
            raise NotifyError(f"Telegram {method} was rejected.")
        return body.get("result")
    except httpx.HTTPError as exc:
        raise NotifyError(_redact_token(str(exc), token)) from None
    except ValueError:
        raise NotifyError(f"Telegram {method} returned invalid JSON.") from None


def profile_action(name):
    # Stable across reordering; renamed/deleted profiles invalidate old buttons.
    return "profile:" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def allowed_profiles(recipient):
    return [p for p in state.list_profiles() if recipient.wants(p)]


def configure_commands(token):
    # The bottom reply keyboard replaces Telegram's blue command menu.
    api_call(token, "deleteMyCommands", {})
    api_call(token, "setChatMenuButton", {"menu_button": {"type": "default"}})


def menu_options(recipient):
    """Button labels and their authorized actions share one source of truth."""
    profiles = allowed_profiles(recipient)
    options = [(f"🚦 קנסות — {p}", profile_action(p)) for p in profiles]
    if profiles:
        options.append(("🚦 קנסות למשפחה", "fines"))
    if recipient.wants_vehicles():
        options.extend([("♿ תג נכה לרכבים", "permits"), ("🔎 בדיקת הכול", "all")])
    return options


def menu(recipient):
    buttons = [{"text": label} for label, _ in menu_options(recipient)]
    return {
        "keyboard": [buttons[i:i + 2] for i in range(0, len(buttons), 2)],
        "resize_keyboard": True,
        "one_time_keyboard": False,
    }


def show_menu(token, recipient):
    send_to_chat(
        token, recipient.chat_id,
        "🔎 <b>KnasWatch</b>\nבחרו בדיקה. התוצאות יישלחו לכאן בסיום.\n"
        "המחשב צריך להיות פועל ומחובר לחשבון Windows.",
        reply_markup=menu(recipient),
    )


def commands_for(action, recipient):
    """Resolve only known actions, checking the live recipient scope each time."""
    profiles = allowed_profiles(recipient)
    flags = ["--unattended", "--force-notify", "--no-challenge-retry"]
    if action == "all" and recipient.wants_vehicles():
        return [["check", "--all", *flags]]
    if action == "permits" and recipient.wants_vehicles():
        return [["permits"]]
    if action == "fines":
        return [["check", "--profile", p, *flags] for p in profiles]
    for profile in profiles:
        if action == profile_action(profile):
            return [["check", "--profile", profile, *flags]]
    return []


class Bot:
    def __init__(self, token):
        self.token = token
        self.busy = threading.Lock()

    def say(self, chat_id, text):
        recipient = next((r for r in vault.load_recipients() if r.chat_id == chat_id), None)
        if recipient is not None:
            send_to_chat(self.token, chat_id, text, reply_markup=menu(recipient))

    def handle(self, update):
        callback = update.get("callback_query")
        message = (callback or {}).get("message") if callback else update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        sender = (callback or message).get("from") or {}
        chat_id = str(chat.get("id", ""))
        # A known chat id alone is insufficient: also require its private owner.
        if chat.get("type") != "private" or str(sender.get("id", "")) != chat_id:
            return
        recipient = next((r for r in vault.load_recipients() if r.chat_id == chat_id), None)
        if recipient is None:
            return
        if callback:
            try:
                api_call(self.token, "answerCallbackQuery", {"callback_query_id": callback["id"]})
            except NotifyError as exc:
                log.warning("Could not acknowledge Telegram button: %s", exc)
            action = callback.get("data", "")
        else:
            text = (message.get("text") or "").strip()
            parts = text.split()
            command = parts[0].split("@")[0].lower() if parts else ""
            if command in ("/start", "/menu", "/help"):
                show_menu(self.token, recipient)
                return
            action = dict(menu_options(recipient)).get(text)
            if action is None:
                action = {"/check": "all", "/fines": "fines", "/permits": "permits"}.get(command)
        commands = commands_for(action, recipient)
        if not commands:
            self.say(chat_id, "הבקשה אינה זמינה לחשבון הזה. להצגת הבדיקות: /menu")
            return
        if not self.busy.acquire(blocking=False):
            self.say(chat_id, "⏳ בדיקה כבר מתבצעת. המתינו לסיום לפני בקשה נוספת.")
            return
        try:
            self.say(chat_id, "⏳ הבדיקה מתחילה. התוצאות יישלחו עם סיומה.")
            threading.Thread(target=self.run_checks, args=(commands, chat_id), daemon=False).start()
        except Exception:
            self.busy.release()
            raise

    def run_checks(self, commands, chat_id):
        try:
            failed = False
            root = Path(__file__).resolve().parent.parent
            # sys.executable may be pythonw, whose inherited streams are None.
            python = Path(sys.executable).with_name("python.exe") if sys.platform == "win32" else Path(sys.executable)
            for index, command in enumerate(commands):
                if index:
                    time.sleep(30)
                result = subprocess.run(
                    [str(python), str(root / "run.py"), *command], cwd=root,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                if result.returncode == 3:
                    self.say(chat_id, "⏳ בדיקה אחרת כבר פועלת במחשב. נסו שוב לאחר סיומה.")
                    return
                failed = failed or result.returncode != 0
            self.say(chat_id, "⚠️ הבדיקה הסתיימה עם תקלה. בדקו את הודעות התוצאות; "
                     "אם חסרה תוצאה, נסו שוב מאוחר יותר." if failed else "✅ כל הבדיקות שביקשתם הסתיימו.")
        except Exception:
            log.exception("Telegram check worker failed.")
            try:
                self.say(chat_id, "⚠️ לא ניתן היה להשלים את הבדיקה. נסו שוב מאוחר יותר.")
            except NotifyError:
                log.warning("Could not send the worker failure notification.")
        finally:
            self.busy.release()


def listen(announce=False):
    with process_lock("telegram-listener"):
        stop_file = state.DATA_DIR / "telegram-stop"
        stop_file.unlink(missing_ok=True)
        telegram = vault.load_telegram()
        if telegram is None:
            raise RuntimeError("Configure Telegram before starting the listener.")
        bot = Bot(telegram.token)
        # Ignore requests queued while the PC/listener was off. The next poll
        # acknowledges this last update, so old button taps are never replayed.
        pending = api_call(telegram.token, "getUpdates", {
            "offset": -1, "timeout": 0, "allowed_updates": ["message", "callback_query"],
        }) or []
        offset = max((u["update_id"] + 1 for u in pending), default=None)
        configure_commands(telegram.token)
        if announce:
            for recipient in vault.load_recipients():
                try:
                    show_menu(telegram.token, recipient)
                    log.info("Telegram check menu delivered to %s.", recipient.label)
                except NotifyError as exc:
                    log.warning("Could not deliver menu to %s: %s", recipient.label, exc)
        log.info("Telegram command listener ready.")
        while not stop_file.exists():
            try:
                payload = {"timeout": POLL_SECONDS, "allowed_updates": ["message", "callback_query"]}
                if offset is not None:
                    payload["offset"] = offset
                updates = api_call(telegram.token, "getUpdates", payload) or []
                for update in updates:
                    if offset is not None and update["update_id"] < offset:
                        continue
                    offset = update["update_id"] + 1
                    # Confirm receipt BEFORE starting work. A lost poll response
                    # or process restart must not repeat an expensive check.
                    api_call(telegram.token, "getUpdates", {
                        "offset": offset, "timeout": 0, "limit": 1,
                        "allowed_updates": ["message", "callback_query"],
                    })
                    try:
                        bot.handle(update)
                    except Exception:
                        log.exception("Could not handle a Telegram request.")
            except NotifyError as exc:
                log.warning("Telegram polling failed: %s", exc)
                time.sleep(5)
        log.info("Telegram command listener stopped.")


def stop_listener():
    """Stop polling gracefully without killing a check already in progress."""
    from .locking import AlreadyRunning
    state.ensure_dir()
    stop_file = state.DATA_DIR / "telegram-stop"
    stop_file.touch()
    deadline = time.monotonic() + 45
    while True:
        try:
            with process_lock("telegram-listener"):
                stop_file.unlink(missing_ok=True)
                return
        except AlreadyRunning:
            if time.monotonic() >= deadline:
                raise RuntimeError("The Telegram listener did not stop; try bot-stop again.") from None
            time.sleep(1)
