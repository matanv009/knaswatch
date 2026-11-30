"""Offline authorization, command routing, worker and process-lock tests."""

import contextlib
import io
import logging
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from knaswatch import bot, locking, notify, schedule, state, vault
from knaswatch import __main__ as cli

PROFILES = ["Person A", "Person B"]
OWNER = vault.Recipient("101", "owner")
SCOPED = vault.Recipient("202", "limited", (PROFILES[1],))


def message(text="/menu", chat_id=101, sender_id=None, chat_type="private"):
    return {"update_id": 10, "message": {
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": chat_id if sender_id is None else sender_id}, "text": text,
    }}


def callback(action="all", chat_id=101, sender_id=None):
    update = message(chat_id=chat_id)
    return {"update_id": 11, "callback_query": {
        "id": "button-1", "from": {"id": chat_id if sender_id is None else sender_id},
        "message": update["message"], "data": action,
    }}


class BotTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(state, "list_profiles", return_value=list(PROFILES)),
            patch.object(vault, "load_recipients", return_value=[OWNER, SCOPED]),
            patch.object(bot, "send_to_chat"), patch.object(bot, "api_call"),
            patch.object(bot.threading, "Thread"),
        ]
        self.profiles, self.recipients, self.send, self.api, self.thread = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        self.service = bot.Bot("secret-token")

    def test_menu_offers_each_profile_both_fines_permits_and_all(self):
        options = bot.menu_options(OWNER)
        actions = [action for _, action in options]
        self.assertEqual(actions, [*(bot.profile_action(p) for p in PROFILES), "fines", "permits", "all"])
        keyboard = bot.menu(OWNER)
        self.assertEqual([b["text"] for row in keyboard["keyboard"] for b in row], [label for label, _ in options])
        self.assertEqual([len(row) for row in keyboard["keyboard"]], [2, 2, 1])
        self.assertTrue(keyboard["resize_keyboard"])
        self.assertFalse(keyboard["one_time_keyboard"])
        self.assertFalse(keyboard.get("is_persistent", False))
        self.assertNotIn("inline_keyboard", keyboard)

    def test_scoped_menu_never_exposes_other_person_or_cars(self):
        self.assertEqual([action for _, action in bot.menu_options(SCOPED)], [bot.profile_action(PROFILES[1]), "fines"])

    def test_reply_button_text_launches_the_correct_profile_check(self):
        label = bot.menu_options(OWNER)[1][0]
        self.service.handle(message(label))
        commands, chat_id = self.thread.call_args.kwargs["args"]
        self.assertEqual(chat_id, "101")
        self.assertEqual(commands, bot.commands_for(bot.profile_action(PROFILES[1]), OWNER))
        self.assertIn("keyboard", self.send.call_args.kwargs["reply_markup"])
        self.api.assert_not_called()

    def test_permit_reply_button_runs_only_the_cars(self):
        label = next(label for label, action in bot.menu_options(OWNER) if action == "permits")
        self.service.handle(message(label))
        self.assertEqual(self.thread.call_args.kwargs["args"][0], [["permits"]])

    def test_scoped_user_cannot_type_a_household_button_label(self):
        for label, action in bot.menu_options(OWNER):
            if action in ("all", "permits", bot.profile_action(PROFILES[0])):
                self.service.handle(message(label, chat_id=202))
        self.thread.assert_not_called()

    def test_unknown_sender_cannot_use_a_reply_keyboard_label(self):
        self.service.handle(message(bot.menu_options(OWNER)[0][0], chat_id=999))
        self.send.assert_not_called()
        self.thread.assert_not_called()

    def test_all_checks_all_profiles_and_cars_with_forced_notifications(self):
        self.assertEqual(bot.commands_for("all", OWNER), [[
            "check", "--all", "--unattended", "--force-notify", "--no-challenge-retry",
        ]])

    def test_fines_only_checks_each_person_without_cars(self):
        commands = bot.commands_for("fines", OWNER)
        self.assertEqual([c[2] for c in commands], PROFILES)
        self.assertTrue(all(c[:2] == ["check", "--profile"] for c in commands))

    def test_permits_only_does_not_open_fines_browser(self):
        self.assertEqual(bot.commands_for("permits", OWNER), [["permits"]])

    def test_scoped_recipient_cannot_forge_household_or_other_profile_actions(self):
        for action in ("all", "permits", bot.profile_action(PROFILES[0])):
            self.assertEqual(bot.commands_for(action, SCOPED), [])
        self.assertEqual(bot.commands_for("fines", SCOPED)[0][2], PROFILES[1])

    def test_removed_profile_button_is_rejected(self):
        self.profiles.return_value = [PROFILES[1]]
        self.assertEqual(bot.commands_for(bot.profile_action(PROFILES[0]), OWNER), [])

    def test_callback_profile_id_does_not_depend_on_list_order(self):
        action = bot.profile_action(PROFILES[0])
        self.profiles.return_value.reverse()
        self.assertEqual(bot.commands_for(action, OWNER)[0][2], PROFILES[0])

    def test_strangers_get_no_reply_and_cannot_trigger_checks(self):
        self.service.handle(message("/check", chat_id=999))
        self.service.handle(callback(chat_id=999))
        self.send.assert_not_called()
        self.api.assert_not_called()
        self.thread.assert_not_called()

    def test_group_and_mismatched_sender_are_rejected(self):
        self.service.handle(message("/check", chat_type="group"))
        self.service.handle(callback(sender_id=999))
        self.send.assert_not_called()
        self.thread.assert_not_called()

    def test_start_shows_menu_without_launching_check(self):
        self.service.handle(message("/start"))
        self.assertIn("reply_markup", self.send.call_args.kwargs)
        self.thread.assert_not_called()

    def test_authorized_button_acknowledged_and_starts_one_worker(self):
        self.service.handle(callback())
        self.api.assert_called_once_with("secret-token", "answerCallbackQuery", {"callback_query_id": "button-1"})
        self.thread.return_value.start.assert_called_once()
        self.assertTrue(self.service.busy.locked())

    def test_second_button_while_busy_never_starts_another_worker(self):
        self.service.handle(callback())
        self.service.handle(callback("permits"))
        self.assertEqual(self.thread.call_count, 1)

    def test_scope_is_reloaded_even_for_an_old_menu_button(self):
        self.recipients.return_value = [SCOPED]
        self.service.handle(callback())
        self.send.assert_not_called()
        self.thread.assert_not_called()

    def test_unrecognized_action_cannot_become_a_shell_command(self):
        self.service.handle(callback("check; shutdown /s"))
        self.thread.assert_not_called()

    def test_delivery_failure_before_worker_start_releases_busy_lock(self):
        self.send.side_effect = notify.NotifyError("offline")
        with self.assertRaises(notify.NotifyError):
            self.service.handle(callback())
        self.assertFalse(self.service.busy.locked())
        self.thread.assert_not_called()

    def test_worker_uses_argv_and_releases_lock_on_success(self):
        self.service.busy.acquire()
        with patch.object(bot.subprocess, "run", return_value=Mock(returncode=0)) as run:
            self.service.run_checks([["permits"]], "101")
        self.assertEqual(run.call_args.args[0][-1], "permits")
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertFalse(self.service.busy.locked())

    def test_worker_reports_scheduled_check_conflict_instead_of_success(self):
        self.service.busy.acquire()
        with patch.object(bot.subprocess, "run", return_value=Mock(returncode=3)) as run:
            self.service.run_checks([["permits"], ["check", "--all"]], "101")
        self.assertEqual(run.call_count, 1)
        self.assertIn("⏳", self.send.call_args.args[2])
        self.assertFalse(self.service.busy.locked())

    def test_failed_check_does_not_report_success_and_other_profile_still_runs(self):
        self.service.busy.acquire()
        with patch.object(bot.subprocess, "run", side_effect=[Mock(returncode=1), Mock(returncode=0)]) as run, patch.object(bot.time, "sleep"):
            self.service.run_checks([["check", "--profile", p] for p in PROFILES], "101")
        self.assertEqual(run.call_count, 2)
        self.assertIn("⚠️", self.send.call_args.args[2])
        self.assertFalse(self.service.busy.locked())

    def test_transport_error_redacts_bot_token(self):
        with patch.object(bot.httpx, "post", side_effect=bot.httpx.ConnectError("https://host/botsecret-token/getUpdates")):
            with self.assertRaises(notify.NotifyError) as caught:
                # Use the actual helper (self.api has replaced the module attr).
                self.patches[3].stop()
                bot.api_call("secret-token", "getUpdates", {})
        self.assertNotIn("secret-token", str(caught.exception))


class IntegrationTests(unittest.TestCase):
    def test_startup_fallback_when_windows_denies_task_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            startup = Path(tmp) / "Startup" / "listener.vbs"
            with patch.object(schedule, "DATA_DIR", Path(tmp)), patch.object(schedule, "ensure_dir"), patch.object(schedule.sys, "platform", "win32"), patch.object(schedule, "_python_for_background", return_value="C:\\Program Files\\Python\\pythonw.exe"), patch.object(schedule, "_listener_startup_path", return_value=startup), patch.object(schedule.subprocess, "run", return_value=Mock(returncode=1, stderr="ERROR: Access is denied.", stdout="")), patch.object(schedule.subprocess, "Popen") as launch:
                result = schedule.create_listener_task()
            self.assertIn("per-user Startup", result)
            script = startup.read_text(encoding="utf-16")
            self.assertIn("bot", script)
            self.assertNotIn("--announce", script)
            self.assertIn('""C:\\Program Files\\Python\\pythonw.exe""', script)
            self.assertIn(", 0, False", script)
            self.assertEqual(launch.call_args.args[0], ["wscript.exe", str(startup)])

    def test_bot_install_says_which_mechanism_it_actually_used(self):
        """A Startup entry is a weaker promise than a task; say so, don't paper over it.

        The printed line used to be the same sentence on both paths, so a run
        that had quietly fallen back still read as a full install.
        """
        for installed, expected, unexpected in [
            (schedule.LISTENER_TASK_NAME, "restarts by itself", "Startup folder"),
            ("KnasWatch Telegram Listener (per-user Startup)", "Startup folder", "restarts by itself"),
        ]:
            out = io.StringIO()
            with patch.object(vault, "load_telegram", return_value=("token", "101")),                  patch.object(cli.scheduler, "create_listener_task", return_value=installed),                  contextlib.redirect_stdout(out):
                self.assertEqual(cli.cmd_bot_install(Mock()), 0)
            printed = out.getvalue()
            self.assertIn(installed, printed)
            self.assertIn(expected, printed)
            self.assertNotIn(unexpected, printed)

    def test_stop_without_running_listener_leaves_no_stale_stop_marker(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "DATA_DIR", Path(tmp)):
            bot.stop_listener()
            self.assertFalse((Path(tmp) / "telegram-stop").exists())

    def test_keyboard_is_passed_to_telegram_without_changing_plain_messages(self):
        with patch.object(notify.httpx, "post", return_value=Mock(status_code=200)) as post:
            notify.send_to_chat("token", "101", "menu", reply_markup={"inline_keyboard": []})
            self.assertEqual(post.call_args.kwargs["json"]["reply_markup"], {"inline_keyboard": []})
            notify.send_to_chat("token", "101", "result")
            self.assertNotIn("reply_markup", post.call_args.kwargs["json"])

    def test_lock_blocks_a_second_process_and_is_released(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "DATA_DIR", Path(tmp)):
            code = (
                "from pathlib import Path; from knaswatch import locking,state; "
                f"state.DATA_DIR=Path({tmp!r}); "
                "\ntry:\n with locking.process_lock('check-run'): pass"
                "\nexcept locking.AlreadyRunning: raise SystemExit(3)"
            )
            with locking.process_lock("check-run"):
                result = subprocess.run([sys.executable, "-c", code], capture_output=True)
                self.assertEqual(result.returncode, 3, result.stderr)
            with locking.process_lock("check-run"):
                pass

    def test_listener_task_is_windowless_at_login_with_no_execution_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            xml = []
            def run(argv, **kwargs):
                if "/Create" in argv:
                    xml.append(Path(argv[argv.index("/XML") + 1]).read_text(encoding="utf-16"))
                return Mock(returncode=0)
            with patch.object(schedule, "DATA_DIR", Path(tmp)), patch.object(schedule, "ensure_dir"), patch.object(schedule.sys, "platform", "win32"), patch.object(schedule, "_python_for_background", return_value="pythonw.exe"), patch.object(schedule, "_listener_startup_path", return_value=Path(tmp) / "listener.vbs"), patch.object(bot, "stop_listener"), patch.object(schedule.subprocess, "run", side_effect=run) as runner:
                schedule.create_listener_task()
            root = ElementTree.fromstring(xml[0])
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            self.assertIsNotNone(root.find("t:Triggers/t:LogonTrigger", ns))
            self.assertEqual(root.findtext("t:Settings/t:ExecutionTimeLimit", namespaces=ns), "PT0S")
            arguments = root.findtext("t:Actions/t:Exec/t:Arguments", namespaces=ns)
            self.assertTrue(arguments.endswith(" bot"))
            self.assertNotIn("--announce", arguments)
            self.assertEqual(runner.call_args.args[0][1], "/Run")
            self.assertFalse((Path(tmp) / "telegram-task.xml").exists())

    def test_registered_task_takes_over_from_an_earlier_startup_fallback(self):
        """An admin re-run after a refused install used to leave both mechanisms.

        The Startup listener kept the lock, the task's run exited "already
        running", and bot-install still said the task had started it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            startup = Path(tmp) / "Startup" / "listener.vbs"
            startup.parent.mkdir()
            startup.write_text("left by the refused install", encoding="utf-16")
            calls = []
            def run(argv, **kwargs):
                calls.append(argv[1])
                return Mock(returncode=0)
            def stop():
                calls.append("stop")
                self.assertFalse(startup.exists(), "stopped before the fallback was removed")
            with patch.object(schedule, "DATA_DIR", Path(tmp)), patch.object(schedule, "ensure_dir"), patch.object(schedule.sys, "platform", "win32"), patch.object(schedule, "_python_for_background", return_value="pythonw.exe"), patch.object(schedule, "_listener_startup_path", return_value=startup), patch.object(bot, "stop_listener", side_effect=stop), patch.object(schedule.subprocess, "run", side_effect=run):
                self.assertEqual(schedule.create_listener_task(), schedule.LISTENER_TASK_NAME)
            self.assertFalse(startup.exists())
            # Stopped after the task exists and before its run, so the task's
            # own listener is the one that ends up holding the lock.
            self.assertEqual(calls, ["/Create", "stop", "/Run"])

    def test_remote_check_parser_disables_delayed_captcha_retry(self):
        args = cli.build_parser().parse_args(["check", "--all", "--unattended", "--force-notify", "--no-challenge-retry"])
        self.assertTrue(args.no_challenge_retry)

    def test_polling_skips_startup_backlog_and_deduplicates_updates(self):
        update = message("/menu")
        update["update_id"] = 51
        calls = []
        handled = []
        def api(token, method, payload):
            calls.append((method, payload))
            if method != "getUpdates":
                return True
            if payload.get("offset") == -1:
                return [{"update_id": 50}]
            if payload.get("timeout") == 0:
                return []
            if sum(m == "getUpdates" and p.get("timeout") == bot.POLL_SECONDS for m, p in calls) == 1:
                return [update, update]
            raise KeyboardInterrupt
        with tempfile.TemporaryDirectory() as tmp, patch.object(state, "DATA_DIR", Path(tmp)), patch.object(vault, "load_telegram", return_value=vault.TelegramConfig("token", "101")), patch.object(bot, "api_call", side_effect=api), patch.object(bot.Bot, "handle", side_effect=handled.append):
            with self.assertRaises(KeyboardInterrupt):
                bot.listen()
        self.assertEqual(handled, [update])
        polls = [p for m, p in calls if m == "getUpdates" and p.get("timeout") == bot.POLL_SECONDS]
        self.assertEqual([p["offset"] for p in polls], [51, 52])


if __name__ == "__main__":
    unittest.main(verbosity=2)
