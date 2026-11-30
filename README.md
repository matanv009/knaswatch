# KnasWatch · בודק קנסות

A daily checker for Israeli traffic fines. It queries the Enforcement and
Collection Authority portal ([ecom.gov.il](https://ecom.gov.il/voucherspa/input/318))
with your ID number and driver's licence number, and sends you a Telegram message
when something new appears.

It can also watch your cars' **disabled parking permit** (תג נכה) status in the
Ministry of Transport's open dataset on
[data.gov.il](https://data.gov.il/he/datasets/ministry_of_transport/rechev-tag-nachim/c8b9f9c8-4612-4068-934f-d4acd2e3c06e),
and tells you where each car stands each morning at 09:00.

Runs entirely on your own computer. There is no server, no account, and no
KnasWatch service — everyone who uses it runs their own copy.

---

## Read this first: how automatic it really is

The government site protects its lookup form with **invisible reCAPTCHA**. That
has real consequences, measured against the live site rather than assumed:

| Setup | Result |
|---|---|
| Plain HTTP requests, no browser | **Never works.** The submit endpoint requires a reCAPTCHA token that only a browser can produce. |
| Hidden (headless) browser | **Always challenged.** Every attempt was served an image puzzle. |
| Normal visible Chrome window | **Usually passes silently**, but not always — repeated checks in a short period get challenged. |
| Cloud / VPS / GitHub Actions | **Expect challenges.** Datacenter IP addresses score badly. |

So KnasWatch opens a real Chrome window for a few seconds each day. Most of the
time the check completes on its own and you only see the Telegram message. When
the site does ask for a CAPTCHA, KnasWatch **stops and asks you to answer it** —
it makes no attempt to detect-proof itself, disguise the browser, or use a
CAPTCHA-solving service. Defeating a site's bot protection is not something this
project does.

If you want notifications with no involvement at all, register for the official
personal area (אזור אישי) at [mgk.eca.gov.il](https://mgk.eca.gov.il/), which can
send alerts about new debts directly. KnasWatch is for people who would rather
poll the public form themselves than hand over another registration.

---

## Security

Your ID and licence numbers are the whole point of the design.

- **They are stored only in the operating system's credential vault** — Windows
  Credential Manager, macOS Keychain, or Linux Secret Service. They are never
  written to a file. That is why this repository is safe to fork and share:
  there is nothing sensitive in it to leak.
- **You type them once, hidden**, like a password. They are never accepted as
  command line arguments, because those are visible to other processes.
- **Notifications and logs never contain them.** Telegram messages carry only the
  profile nickname and the result. The log formatter additionally masks any run
  of 7 or more digits, so a careless future log line cannot leak one either.
  The one deliberate exception is a vehicle number in a parking permit message,
  where the number *is* the message; even there, the log and `state.json` get it
  masked down to its last three digits.
- **Settings live outside this folder**, in `%LOCALAPPDATA%\KnasWatch`, so nothing
  can be committed by accident.
- **You can take them off the machine again.** `knaswatch.bat uninstall` deletes
  the vault entries, the settings and the browser sessions — deleting the folder
  alone would leave the numbers behind in Credential Manager.

Full threat model, including what this does *not* protect against: [SECURITY.md](SECURITY.md).

---

## Install

Requires [Python 3.10+](https://www.python.org/downloads/) (tick **"Add
python.exe to PATH"** while installing) and Google Chrome.

**On Windows, no terminal needed:**

1. Download this repository — green **Code** button → **Download ZIP** — and
   unzip it somewhere permanent, like your Documents folder.
2. Double-click **`install.bat`** and wait. It creates the virtual environment,
   installs the four dependencies, and downloads the browser.
3. Double-click **`knaswatch.bat`** and choose option **1** to set up.

`install.bat` is safe to run again; it repairs a half-finished install. If you
launch `knaswatch.bat` before installing, it tells you so rather than failing
with `ModuleNotFoundError: No module named 'playwright'`.

Prefer the command line, or on macOS/Linux:

```bash
git clone <your-fork-url> knaswatch
cd knaswatch
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m playwright install chromium
```

Calling `.venv\Scripts\python.exe` directly avoids activation entirely, which
saves a common mistake: a plain `python` picks up your system installation,
where the dependencies are not installed.

## Set up

On Windows, **double-click `knaswatch.bat`** in Explorer. It opens a menu — choose
option 1 for first-time setup. The window stays open so you can read the results.

Or from a terminal, where the launcher always picks the right Python regardless of
which directory you are in:

```bash
knaswatch.bat setup
```

On macOS and Linux:

```bash
.venv/bin/python -m knaswatch setup
```

The wizard walks through three things:

1. **Profiles.** One per person — you, a partner, a parent. Each has a nickname
   and their own ID and licence number. The nickname is all that ever appears in
   notifications. On Windows, prefer plain Latin letters (`Barak`, `Dad`): a
   console window lays Hebrew out left to right, so a Hebrew nickname is shown
   back to front and cannot be typed in at all. Nothing breaks if you use Hebrew
   anyway — every command that needs a person offers a numbered list.
2. **Telegram.** Message [@BotFather](https://t.me/BotFather), send `/newbot`,
   and paste the token. KnasWatch then shows a pairing code on screen — send it
   to your bot from your phone, and only the chat that sends that exact code is
   linked (so a stranger who happens to message your bot can never become the
   recipient). A test message confirms the link.
3. **Schedule.** Creates a daily Windows task.

## Use

Double-click `knaswatch.bat` for the menu, or name a command:

```bash
knaswatch.bat telegram          # connect Telegram notifications
knaswatch.bat recipients        # who currently gets the alerts
knaswatch.bat add-recipient     # also alert someone else's Telegram
knaswatch.bat check --all       # check everyone now
knaswatch.bat status            # configuration and last results
knaswatch.bat add-profile       # add another person
knaswatch.bat permits           # check the cars' parking permits now
knaswatch.bat add-vehicle       # watch another car's parking permit
knaswatch.bat remove-vehicle    # stop watching a car
knaswatch.bat change-numbers    # correct someone's ID or licence number
knaswatch.bat remove-profile    # delete one person, leaving the others
knaswatch.bat unschedule        # remove the daily task
knaswatch.bat uninstall         # delete everything KnasWatch stored
```

`change-numbers`, `remove-profile` and `rename-profile` ask which person from a
numbered list when you do not name one — which is the only workable way to pick
somebody whose nickname is Hebrew.

### Disabled parking permits (תג נכה)

Add a car with **17** in the menu (`add-vehicle`) and the daily 09:00 check tells you where
it stands: *לרכב מספר 1234567 יש תג נכה*, or *אין תג נכה*. Both answers are sent
each morning — unlike fines, where an unchanged result is not news, this one is a
confirmation you asked to see. Menu **16** (`permits`) runs it on its own,
without opening a browser.

Three things worth knowing:

- **It has its own 09:00 Windows task.** There is no random delay or catch-up
  at login if the morning was missed. Fines retry tasks skip permits, so they
  cannot send overnight or evening permit messages. The PC must be logged in
  and online at 09:00. Manual checks and Telegram buttons still work anytime.
  The permit lookup is a plain query
  against an open dataset, so no CAPTCHA stands in front of it. Running it
  independently means a challenge on the fines site — or a Chrome that will not start — cannot
  take the permit answers down with it.
- **A failed lookup is never reported as "no permit".** The dataset lists the
  cars that *have* one, so every failure produces an empty answer; each one is
  reported as a failure in its own words instead.
- **The vehicle number is stored like every other number here** — in the
  credential vault, typed in rather than passed on a command line. The log file
  and `state.json` only ever see it masked (`****479`); the full number appears
  in the Telegram message, which is the point of the message.

Vehicle messages go to the recipients who hear about *everyone*. Somebody
subscribed to one person's fines only is not sent the household's cars.

### "No match between the ID and the licence number"

That message from the site means the two numbers do not belong to the same
person. It is the ordinary result of a typo: they are hidden while being typed,
and for a household they are entered one person after another. Fix it with
option **13** in the menu (`change-numbers`), which changes one number or both
and leaves the rest of that person's setup — their alert routing, their place in
the schedule — alone. The stored result is cleared at the same time, so the next
check is a real one rather than one skipped as "already done today".

KnasWatch also refuses to submit at all unless the form still holds exactly what
it typed. The site's page rewrites its own fields as it renders, and a value
that lands mid-render used to be replaced silently — which is how one person's
ID could be submitted together with another person's licence number.

### Removing a person, or all of it

`remove-profile` (menu **14**) deletes one person: their numbers, their results
and their saved browser session. Everyone else keeps working, and anyone who was
subscribed only to that person stops receiving alerts rather than silently
starting to receive everybody's.

`uninstall` (menu **15**) undoes the installation: every stored number, the
Telegram token and recipient list, the scheduled task, and the whole data folder
including the saved browser sessions and the log. It asks you to type
`UNINSTALL` in full first, and it tells you if anything could not be removed.
What it deliberately leaves alone is this folder — delete it yourself — and the
bot you made in Telegram, which you remove with `/deletebot` at
[@BotFather](https://t.me/BotFather).

## Scheduling

### Less frequent fines checks

`knaswatch.bat config --fines-weekday monday` runs one automatic fines attempt
per person on Mondays, at the first scheduled trigger while the PC is logged in
(normally 09:00–09:20). Manual checks do not move this weekly appointment.
A CAPTCHA refusal gets one more try 15-25 minutes later in the same run; any
other failure waits until the following Monday. If the PC is off all Monday, that
week's automatic fines check is skipped. Car permit checks stay on their schedule.

`knaswatch.bat config --fines-every-days 7` limits automatic fines checks to
one attempt per person every seven days. Use `3` for every three days, `1`
for once per 24 hours, or `off` for manual checks only. An unsuccessful attempt
also starts this interval: later scheduled triggers do not retry a failed
connection. Automatic checks in this mode make one browser attempt with no
immediate retry. The single exception is a CAPTCHA challenge, which gets one
more attempt 15-25 minutes later: a refusal is a coin flip on that visit, and
without the retry one refusal cost the whole interval. Telegram buttons still run checks on
request, and parking permit checks keep their existing schedule.

This limit is applied by the checker, so it also works with an existing Windows
task without needing permission to replace that task. Without an explicit
`--fines-every-days` setting, the original scheduling behavior below is retained.

`knaswatch.bat config --fines-every-days existing` is the way back to it, and
clears a `--fines-weekday` setting too. It is the only value that restores the
full retries and the same day's spare triggers: every interval, `1` included,
caps a run at one browser attempt plus that single CAPTCHA retry, and a check
that still fails waits for the next interval. `off` is not the way back - that means
manual checks only. `knaswatch.bat config` prints the current setting.

### Does the computer need to be on 24/7?

**No.** The scheduled task is created with "start as soon as possible after a
missed start", so a check missed while the machine was off simply runs the next
time you log in. A daily check has no need for precise timing, and three
triggers a day give it several chances to catch you logged in.

What it does need is to be **logged in** at some point during the day — not just
powered on. The task runs as you (which is why no Windows password is ever
stored), and the check drives a visible browser window, which needs an
interactive session. If the PC stays off for a week, you get one check when you
next log in, not seven.

There is no server involved, and nothing runs while your machine is off. If you
want a genuinely daily check without thinking about it, any always-on home
machine works — a mini PC or a Raspberry Pi on your home network is ideal,
because a residential IP is also what keeps the CAPTCHA quiet (see below).

### About the CAPTCHA

The site is protected by invisible reCAPTCHA. It is *invisible* by design: a
normal-looking session passes with no interaction at all, and an image challenge
only appears when the session looks automated. KnasWatch does not solve
challenges — it avoids provoking them:

- **A visible browser window.** Measured against the live site, a hidden
  (headless) browser is challenged far more often. `--headless` exists but is not
  the default for this reason.
- **Real Chrome with a persistent profile**, kept in the data folder, so the
  session looks like a returning user rather than a fresh robot every time.
- **A separate browser profile per person.** One browser submitting several
  different identity documents is a pattern no household produces, and a shared
  cookie jar would let one person's damaged score be inherited by everybody else.
- **Roughly one visit per day per person**, at a time that varies by up to 20
  minutes. Frequency is the single biggest factor: several submissions in a few
  minutes will get you challenged, a daily check generally will not.
- **A few minutes between people in the same run**, rather than one after
  another within seconds.
- **Three scheduled attempts a day, not three visits.** The later runs use
  `--if-stale 12` and exit immediately once the day's check has succeeded. They
  exist only so that an occasional challenge costs a few hours instead of the
  whole day.

If a challenge does appear while you are at the machine, answer it once in the
window; that also improves how the profile is scored afterwards. Unattended runs
never sit waiting for a click — they send one Telegram message and stop. To
finish an interrupted check afterwards, open `knaswatch.bat` and choose **12**
(*Finish an interrupted check*): whoever already succeeded today is skipped, so
only the person who was challenged is visited again.

`knaswatch.bat schedule --at 09:00` creates a Windows scheduled task with two
deliberate settings:

- **Run only when logged on**, so no Windows account password is ever stored.
- **Start as soon as possible after a missed start**, so **the computer does not
  need to be on 24/7**. If it was off at 09:00, the check runs at the next login.

The scheduled run passes `--unattended`: with nobody sitting there, a CAPTCHA
challenge cannot be waited on. It is retried once, 15-25 minutes later, because
a challenge is a per-attempt decision rather than a lasting one — the same
numbers refused at 09:12 often go through cleanly at 09:34. If the second
attempt is challenged too, the run gives up and tells you by Telegram.

On macOS or Linux, add a cron entry instead:

```bash
0 9 * * * cd /path/to/knaswatch && .venv/bin/python -m knaswatch check --all --unattended
```

## Notifications

### Request checks from Telegram

Run `knaswatch.bat bot-install` once to enable the command listener. It starts
immediately and at Windows login without sending an automatic instruction message.
If Windows denies task registration, a per-user Startup entry is used instead.
Send `/menu` or `/start` to show it again. The buttons check one person's fines,
everyone's fines, all watched cars' disabled parking permits, or everything.
The compact button keyboard stays available at the bottom of the chat, with
two buttons per row. It can be hidden using Telegram's keyboard control.
The separate blue command-menu button is disabled.
`/check` checks everything; `/fines` checks the profiles you can access;
`/permits` checks all watched cars.

The PC must be on, online and logged in. Telegram requests always send results,
including unchanged results. Normal notification routing still applies, so the
other subscribed recipients also receive the results. A CAPTCHA is reported
immediately rather than holding the Telegram request for a delayed retry; it
still needs a person at the PC to finish it through the normal check menu.

Only existing paired private chats can request checks. Profile-limited recipients
can only check their assigned profiles and cannot check the household's cars.
Checks cannot overlap manual or scheduled checks; another request while busy is
declined. Messages queued while the listener is off are discarded on startup.

`knaswatch.bat bot-stop` stops the listener and removes its startup task. Stop it
before pairing another recipient (`add-recipient`) or reconnecting Telegram,
then run `bot-install` again. Uninstall removes the listener startup entry too. For a
foreground listener, including on macOS/Linux, run `python -m knaswatch bot`.

You are messaged when something changes, not every day:

- **New or changed fines** — the list and the total.
- **Fines cleared** — when a previously reported debt is gone.
- **A failed fines check** — after every unsuccessful run, including the first.
- **A CAPTCHA challenge** — after every run that could not complete, asking you
  to run the check yourself.

A daily "all clear" is off by default. Turn it on by setting
`"notify_all_clear": true` in `%LOCALAPPDATA%\KnasWatch\config.json`.

## Being a good neighbour

One request per person per day, or two on a day the first is challenged, and
retried at most twice with a delay. This is a personal query against a public
form, at a volume far below normal human use.
Please do not raise the frequency.

## Licence

MIT. Provided as-is; always confirm anything important against the official site.
