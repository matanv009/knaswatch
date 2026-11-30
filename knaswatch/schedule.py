"""Creates the daily Windows scheduled task.

Two deliberate choices: the task runs only when the user is logged on (so no
Windows account password ever has to be stored), and it starts as soon as
possible after a missed start (so the machine does not need to be on 24/7 -
a check missed overnight simply runs at the next boot).

The two-hour execution limit is sized for the worst case rather than the usual
one: a run that is challenged on every person waits out a CAPTCHA retry gap for
each of them (see checker.CHALLENGE_RETRY_GAP) on top of the spacing between
people. One hour used to be enough and would now cut such a run short - killing
it in the middle of exactly the retry that was meant to rescue it. Overlap is
not a risk here: MultipleInstancesPolicy drops a trigger that fires while the
previous run is still going.
"""

import getpass
import os
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

from .state import DATA_DIR, ensure_dir

TASK_NAME = "KnasWatch Daily Check"
PERMIT_TASK_NAME = "KnasWatch Parking Permits"
LISTENER_TASK_NAME = "KnasWatch Telegram Listener"

_TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>KnasWatch - daily check for Israeli traffic fines.</Description>
  </RegistrationInfo>
  <Triggers>
{triggers}  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{workdir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _python_for_background() -> str:
    """Prefer pythonw.exe so the daily run does not flash a console window."""
    executable = Path(sys.executable)
    windowless = executable.with_name("pythonw.exe")
    return str(windowless if windowless.exists() else executable)


_TRIGGER = """    <CalendarTrigger>
      <StartBoundary>2026-01-01T{time}:00</StartBoundary>
      <Enabled>true</Enabled>
      <RandomDelay>PT20M</RandomDelay>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
"""


def parse_time(at_time: str) -> tuple:
    """Validate an HH:MM string, raising RuntimeError with a readable message.

    RuntimeError rather than ValueError because that is what the CLI catches;
    an unvalidated value used to surface as a raw traceback, and '25:00' used to
    be accepted and silently wrapped round to 01:00.
    """
    parts = (at_time or "").split(":")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        raise RuntimeError(f"'{at_time}' is not a time. Use HH:MM, for example 09:00.")

    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise RuntimeError(f"'{at_time}' is not a valid time of day (00:00 to 23:59).")
    return hour, minute


def _retry_times(at_time: str, count: int = 3, gap_hours: int = 5) -> list[str]:
    """The main time plus spare attempts later the same day.

    Only the first one normally contacts the site: the later runs use --if-stale
    and do nothing once the day's check has succeeded. They exist so that a rare
    CAPTCHA challenge costs a few hours rather than the whole day.
    """
    hour, minute = parse_time(at_time)
    return [f"{(hour + gap_hours * i) % 24:02d}:{minute:02d}" for i in range(count)]


def create_task(at_time: str = "09:00") -> str:
    if sys.platform != "win32":
        raise RuntimeError(
            "Automatic scheduling is implemented for Windows only. "
            "On macOS/Linux add a cron entry - see the README."
        )

    ensure_dir()
    project_root = Path(__file__).resolve().parent.parent
    triggers = "".join(_TRIGGER.format(time=t) for t in _retry_times(at_time))
    # Every interpolated value is XML-escaped: a username or an install path
    # containing '&' (or '<') would otherwise produce a malformed document and
    # schtasks would fail with an unhelpful error.
    xml = _TASK_XML.format(
        triggers=triggers,
        user=escape(getpass.getuser()),
        command=escape(_python_for_background()),
        # run.py rather than "-m knaswatch": the module form resolves the package
        # from the working directory, which a scheduled task cannot be relied on
        # to provide, and the resulting ImportError is invisible under pythonw.
        # --if-stale 12 keeps this to one real visit per day while letting the
        # morning trigger win every day. A 20-hour threshold meant that a check
        # which succeeded in the evening blocked the next morning's run, so the
        # daily check drifted later and later and stayed there.
        arguments=escape(f'"{project_root / "run.py"}" '
                         "check --all --unattended --if-stale 12 --skip-permits"),
        workdir=escape(str(project_root)),
    )

    # Register the independent morning check before disabling permits in the
    # fines task. A registration failure must not silently remove all permits.
    create_permit_task()
    _register_task(TASK_NAME, xml)
    return TASK_NAME


def create_permit_task() -> str:
    """Permits at 09:00 local time, without jitter or missed-start catch-up."""
    if sys.platform != "win32":
        raise RuntimeError("Automatic scheduling is implemented for Windows only.")
    project_root = Path(__file__).resolve().parent.parent
    trigger = _TRIGGER.format(time="09:00").replace(
        "<RandomDelay>PT20M</RandomDelay>", "<RandomDelay>PT0S</RandomDelay>"
    )
    xml = _TASK_XML.format(
        triggers=trigger,
        user=escape(getpass.getuser()),
        command=escape(_python_for_background()),
        arguments=escape(f'"{project_root / "run.py"}" permits'),
        workdir=escape(str(project_root)),
    ).replace(
        "<StartWhenAvailable>true</StartWhenAvailable>",
        "<StartWhenAvailable>false</StartWhenAvailable>",
    ).replace(
        "daily check for Israeli traffic fines.",
        "09:00 disabled parking permit check.",
    )
    _register_task(PERMIT_TASK_NAME, xml)
    return PERMIT_TASK_NAME


def _register_task(name: str, xml: str) -> None:
    ensure_dir()
    xml_path = DATA_DIR / "task.xml"
    xml_path.write_text(xml, encoding="utf-16")

    result = subprocess.run(
        ["schtasks", "/Create", "/TN", name, "/XML", str(xml_path), "/F"],
        capture_output=True,
        text=True,
    )
    xml_path.unlink(missing_ok=True)

    if result.returncode != 0:
        raise RuntimeError(
            f"schtasks failed: {(result.stderr or result.stdout).strip()}"
        )


def delete_task() -> None:
    for name in (TASK_NAME, PERMIT_TASK_NAME):
        subprocess.run(
            ["schtasks", "/Delete", "/TN", name, "/F"],
            capture_output=True,
            text=True,
        )


def task_status() -> str:
    result = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK_NAME],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return "not scheduled"
    return result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "scheduled"


def create_listener_task() -> str:
    """A persistent local listener, under the same interactive Windows account."""
    if sys.platform != "win32":
        raise RuntimeError("On this platform run 'python -m knaswatch bot' in your session.")
    ensure_dir()
    project_root = Path(__file__).resolve().parent.parent
    xml = _TASK_XML.format(
        triggers="    <LogonTrigger><Enabled>true</Enabled></LogonTrigger>\n",
        user=escape(getpass.getuser()),
        command=escape(_python_for_background()),
        arguments=escape(f'"{project_root / "run.py"}" bot'),
        workdir=escape(str(project_root)),
    ).replace("<ExecutionTimeLimit>PT2H</ExecutionTimeLimit>",
              "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
              "    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>")
    xml = xml.replace("KnasWatch - daily check for Israeli traffic fines.",
                      "KnasWatch - private Telegram check controls.")
    xml_path = DATA_DIR / "telegram-task.xml"
    try:
        xml_path.write_text(xml, encoding="utf-16")
        result = subprocess.run(
            ["schtasks", "/Create", "/TN", LISTENER_TASK_NAME, "/XML", str(xml_path), "/F"],
            capture_output=True, text=True,
        )
    finally:
        xml_path.unlink(missing_ok=True)
    if result.returncode != 0:
        # Some Windows accounts cannot register tasks even at LeastPrivilege.
        # A per-user Startup entry needs no administrator rights.
        if "access is denied" in (result.stderr or result.stdout).lower():
            return _install_listener_startup()
        raise RuntimeError(f"Could not install Telegram listener: {(result.stderr or result.stdout).strip()}")
    # The task is registered, so a Startup entry left by an earlier install that
    # was refused a task is now a second way to start the same listener. Left in
    # place it won: the listener it had started held the lock, the task's own
    # run exited "already running", and the listener stayed the one with nothing
    # to restart it - while this printed that the task had started it. Stopping
    # the running listener hands it to the task now rather than at next login.
    _listener_startup_path().unlink(missing_ok=True)
    from .bot import stop_listener
    stop_listener()
    result = subprocess.run(
        ["schtasks", "/Run", "/TN", LISTENER_TASK_NAME], capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Could not start Telegram listener: {(result.stderr or result.stdout).strip()}")
    return LISTENER_TASK_NAME


def delete_listener_task() -> None:
    if sys.platform != "win32":
        return
    from .bot import stop_listener
    stop_listener()
    _listener_startup_path().unlink(missing_ok=True)
    subprocess.run(["schtasks", "/Delete", "/TN", LISTENER_TASK_NAME, "/F"],
                   capture_output=True, text=True)


def _listener_startup_path() -> Path:
    return (Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu"
            / "Programs" / "Startup" / "KnasWatch Telegram Listener.vbs")


def _install_listener_startup() -> str:
    project_root = Path(__file__).resolve().parent.parent
    startup = _listener_startup_path()
    startup.parent.mkdir(parents=True, exist_ok=True)
    command = subprocess.list2cmdline([
        _python_for_background(), str(project_root / "run.py"), "bot",
    ])
    # VBScript quotes are doubled; UTF-16 also supports non-Latin install paths.
    script = 'Set shell = CreateObject("WScript.Shell")\r\n'
    script += f'shell.Run "{command.replace(chr(34), chr(34) * 2)}", 0, False\r\n'
    startup.write_text(script, encoding="utf-16")
    subprocess.Popen(["wscript.exe", str(startup)], creationflags=subprocess.CREATE_NO_WINDOW)
    return "KnasWatch Telegram Listener (per-user Startup)"
