# towncal

**Your community's events, in your own calendar.** One file, no dependencies, no cloud, no
database, no Docker.

![A finished calendar: games, story times and town events of one month](docs/family-calendar.png)

I built towncal because I was tired of checking separate websites and juggling different calendars for
town events, the rec hockey teams I play on, and the NHL teams I follow. I wanted everything to update
automatically in my self-hosted Radicale calendars, so my wife and I could see what was coming up on our
phones.

## Quick start

Five minutes, no calendar server, no account. You need Linux, a BSD or macOS with Python 3.11 or newer, and git
(on Debian and Ubuntu: `sudo apt install git python3-venv`).

**1. Install** it into a folder of its own:

```
git clone https://github.com/philymaniz/towncal.git
python3 -m venv ~/towncal-venv
~/towncal-venv/bin/pip install ./towncal      # installs the command ~/towncal-venv/bin/towncal
```

It also works without an installation: copy `towncal.py` anywhere and write `python3 /path/to/towncal.py`
wherever this text says `towncal`.

**2. Write a config.** This one takes the games of one hockey team from the league itself. (If you have a towncal
config already, choose another file name here and add `--config FILE` after `towncal` below.)

```
mkdir -p ~/.config/towncal
cat > ~/.config/towncal/towncal.toml <<'END'
[[calendar]]
name = "family"
display_name = "Family"
timezone = "America/New_York"     # yours, such as America/Chicago or Europe/Berlin
file = "~/family.ics"             # the calendar is written here

[[calendar.source]]
id = "bruins"
name = "Boston Bruins"
type = "nhl_schedule"
team = "BOS"                      # the three letters of the team in its scores
END
```

**3. Run it:**

```
~/towncal-venv/bin/towncal run
```

It prints a line `ADD` for each game ahead and ends like this (the number depends on the season; in summer there
may be no games yet):

```
Family: 45 events added, 0 changed, 0 as before.
  Calendar: /home/you/family.ics
```

**4. Open `family.ics`** with your calendar program (a double click, or "Import" in its menu). Each game is there
in your time zone, with the arena and the TV channels.

**5. Run it again** whenever you like. Nothing is entered twice, only changes are written:

```
Family: 0 events added, 0 changed, 45 as before.
```

**6. Keep it up to date.** `~/towncal-venv/bin/towncal schedule` shows a line for your crontab and adds it after your
"yes". towncal then runs four times a day by itself.

Next: events of your town, library or club instead of hockey: `~/towncal-venv/bin/towncal setup` asks for their
websites and writes the config (see "Your first calendar"). To have the calendar on your phones, and up to date by
itself, read [The calendar on your phone](docs/phone.md).

To look around first, [examples](examples/README.md) has three configs with made-up websites (a town, a library, and a
team) that run on your own computer.

## What it does

Keep the public events of your town, its library and its local organizers in one calendar of your
own. towncal reads the event pages those sites already publish, keeps the events you care about
(festivals, concerts, story times; not board meetings or garbage schedules), merges the same event
announced by several sites into one entry, and writes the result to a dedicated calendar on your
CalDAV server, or to an `.ics` file if you have no such server (see "A calendar in a file"). Subscribe
to that calendar from your phone and the town's events are simply there.

**Sports schedules too.** towncal is just as handy for sports. Most rec league sites (hockey,
soccer, softball and so on) publish each team's schedule as an iCalendar feed, and so do
professional leagues and their teams. Add every team you play on or follow as an `ics_feed` source
and all the games are in one calendar (or one calendar each), for you, your family and your
teammates to subscribe to. Set `past_days` and the final score added to a game's title still
arrives after the game; switch on `mirror_delete` and a game that is removed or rescheduled does
not linger (see ["Supported sources"](docs/sources.md) and
["Mirror calendars"](docs/configuration.md#mirror-calendars-mirror_delete)). If your league or rink publishes only one
calendar with every team's games, towncal takes out those of your team (see
["One team out of a shared calendar"](docs/sources.md#one-team-out-of-a-shared-calendar)).

- One Python file, standard library only (Python 3.11+), POSIX (Linux, BSD, macOS).
- Tested on Linux and FreeBSD, and with four CalDAV servers (see "What it supports").
- Run it from cron or a systemd timer, a few times a day.
- It only adds and updates its own entries. It never deletes anything, unless you switch on the
  opt-in special case `mirror_delete` for a calendar (see
  ["Mirror calendars"](docs/configuration.md#mirror-calendars-mirror_delete)).

```
towncal run --dry-run     # fetch, plan, print what would change; writes nothing (also before provision)
towncal provision         # create the calendar collection on the CalDAV server
towncal run               # fetch and write the changes
towncal run --verbose     # also on a terminal the log lines level=info and level=ok (docs/configuration.md, "Logging")
towncal status            # last runs, per-source health (--json for a program)
towncal discover URL      # which source types fit a website? prints config blocks to paste
towncal setup             # asks a few questions and writes the config of a first calendar
towncal schedule          # runs it four times a day by cron, after your "yes" (--remove takes it out)
```

## What it supports

Only what was tested is in this table. A row that names a version of towncal was last tested in full with that one. The
websites and feeds are in ["Supported sources"](docs/sources.md).

| | Supported | How it is known |
|---|---|---|
| Python | 3.11, 3.12, 3.13, 3.14, 3.15 | The automatic tests run on each of them, for every push and pull request |
| Operating system | Ubuntu | The automatic tests. Also a run of all tests with a real Radicale on Ubuntu 24.04: towncal 0.10.0 with Python 3.12, and 0.6.0 with each of these Python versions |
| Operating system | FreeBSD 15 | A run of all tests with a real Radicale on Python 3.12: towncal 0.7.0. Regular runs from cron: 0.7.0 and 0.8.0 |
| CalDAV server | Radicale | A run of all tests with the real server: towncal 0.10.0 on Ubuntu with Python 3.12, and 0.7.0 on FreeBSD |
| CalDAV server | Nextcloud, Baïkal, Xandikos | A run of `tests/test_own_server.py` against the real server, on Ubuntu: towncal 0.7.0, shortly before its release |

The versions of the servers and their settings are in ["CalDAV servers"](docs/configuration.md#caldav-servers).

Other Linux systems, other BSDs, macOS, and other CalDAV servers should work, but they have not been tested yet. Reports
are welcome.

## What it does not do

towncal leaves these out on purpose, so that it stays small:

- It has no web page, no accounts, and no cloud service. It writes a calendar, and your calendar app shows it.
- It does not stay in the background. cron or a systemd timer starts it, and it ends when the calendars are written.
- It knows one CalDAV server and one account on it for each config. Another account needs a config of its own.
- It does not log in to a website, and it does not get around a block. `nps_events` needs an API key, which you get
  yourself and for free.
- It does not read what robots.txt refuses. Only you can allow it, for the address of an iCalendar feed that you name
  (see ["Google calendars"](docs/sources.md#google-calendars)).
- It has no browser in it and runs no scripts of a page.
- It does not guess. A date without a time becomes an entry for the whole day that says so.
- It adds no reminders of its own.
- It needs no other Python packages, no database, and no Docker.
- It does not run on Windows.

What it never does to your calendar is in "Safety rules".

## Documentation

- [Supported sources](docs/sources.md): the websites and feeds that towncal can read, how to recognise them, and what to
  put in the config. Among them are town, library, and school websites, public meetings, sports leagues, national parks,
  Google calendars, and any plain iCalendar feed.
- [Configuration](docs/configuration.md): every setting, taking over a calendar of another importer,
  [mirror calendars](docs/configuration.md#mirror-calendars-mirror_delete), [logging](docs/configuration.md#logging),
  and [CalDAV servers](docs/configuration.md#caldav-servers).
- [How it works](docs/how-it-works.md): the steps of a run, and the [safety rules](docs/how-it-works.md#safety-rules) in
  full.
- [The calendar on your phone](docs/phone.md): import or subscribe, and the steps for iPhone and Android.

## Your first calendar

towncal is installed as in step 1 of the quick start. You also need a place for the calendar: an account on a CalDAV
server ([Radicale](https://radicale.org/) is a small one that you can run yourself), or just a file (see "A calendar in
a file").

```
export PATH="$HOME/towncal-venv/bin:$PATH"  # so that this shell finds towncal by its name
mkdir -p ~/.config/towncal
```

With a CalDAV server, put its password into a file that only you can read:

```
(umask 077; printf '%s\n' 'the-caldav-password' > ~/.config/towncal/caldav.pass)
```

**The short way is `towncal setup`.** It asks for the name of the calendar, the time zone, one or more websites, and
where the calendar goes: a calendar file (the default) or a CalDAV server. It looks at each website like
`towncal discover`, shows the first events it finds and says why a site cannot be used. When the events have
categories ("Kids", "Seniors"), it lists them and you choose. At the end it writes the config, offers to run towncal
regularly (see "Run it regularly") and prints the next command. An existing config or calendar file is never changed, a
password is never asked for, and until the last question nothing is written (Ctrl-C stops it). It does not know the
leagues (`nhl_schedule`, `mlb_schedule`) and sets no filter but the one for categories: add those to the config by hand.

The categories are those of the events in the next weeks. Choose some and the others are left out, also events without
a category and categories that the site adds later; to change that edit `only_category` (for a CivicPlus town
`categories`) in the config.

By hand:

1. **Copy the example** from the folder in which you ran `git clone`. If the config of the quick start is there, rename
   it first:

   ```
   cp -n towncal/towncal.example.toml ~/.config/towncal/towncal.toml   # -n: a config that is there stays
   ```

   **Edit `~/.config/towncal/towncal.toml`.** In `[global]`: `caldav_url` and `caldav_user`. In
   `[[calendar]]`: `name`, `display_name`, `description`, `match_ignore_words` (the town's name), `timezone`, and
   `collection`, the path of the new calendar on the server (on Radicale `/<user>/<a name>/`). Without a server write
   `file = "~/mytown.ics"` in place of `collection`, and leave out `caldav_url`, `caldav_user` and `password_file`.
2. **Delete the example's sources**, every `[[calendar.source]]` block down to the end of the file: their
   towns and example.org / example.com addresses are made up and only give errors.
3. **Add your own.** `towncal discover https://www.your-town.example/` looks at a website and prints a block
   for each source type that fits (the pause between two requests is kept, so this can take a minute).
   Paste a block at the end of the config, below its `[[calendar]]`. Shorten `id` and `name` now if you
   like: the `id` must stay the same later, or every event counts as a new one. When `discover` finds
   nothing, look at ["Supported sources"](docs/sources.md).
4. **Look before writing:**

   ```
   towncal run --dry-run
   ```

   Each new event is a line `WOULD ADD`. Below the result, a line `source library: 27 events listed, 5 taken`
   says for each source how many events the site lists and how many of them are taken. Few or none taken: they
   are in the past, or the filters leave them out. The example's `exclude_title` drops meetings, closings,
   deadlines and the like, so take lines out of it for a calendar of public meetings. Repeat this step after each
   change.
5. **Write the calendar:**

   ```
   towncal provision           # creates it on the server (not needed for a file)
   towncal run
   ```

   The run ends in plain words: `Exampleton Events: 5 events added, 0 changed, 0 as before.`, and where the calendar
   is. A second run says `0 events added, 0 changed, 5 as before`. When something failed, it says what, why and how to
   try again. `towncal status` shows when the last runs were, in the time zone of your computer, what the
   last finished one changed, and for each source when it was last read, how many events it listed, how many were
   taken, and what failed since then.
6. **Open it on your phone or computer**: add your account of the CalDAV server (address, user, password)
   in the calendar settings; the new calendar is one of the account's calendars. On Android this needs an
   app such as DAVx5. For a calendar in a file see "A calendar in a file".

## Run it regularly

A few times a day is enough. **`towncal schedule`** does it with cron: it shows the line, asks, and adds it to your own
crontab at 6, 11, 16 and 21 o'clock, at a minute that differs from one computer to the next. Your other lines stay as
they are, a second call adds nothing twice, and `towncal schedule --remove` takes the line out again. What the last run
said is in `last-run.txt` in the `state_dir` (`~/.local/state/towncal`); `towncal status` shows how the sources are.
It needs the program `crontab` and a running cron service, which some Linux desktops do not have: use the systemd timer
below there. cron does not know your environment variables, so a password or key has to be in a file. A line
`SHELL=/bin/csh` in your crontab does not work with it, the line is for `sh`.

By hand (`crontab -e`), at minute 17 and so not on the hour:

```
17 6,11,16,21 * * *  $HOME/towncal-venv/bin/towncal run >> $HOME/towncal.log 2>&1
```

The full path is needed because cron does not know your `PATH`. Without the part after `run`, cron mails
you the output of every run.

Or with a systemd timer of your user. `~/.config/systemd/user/towncal.service`:

```
[Unit]
Description=Update the towncal calendars

[Service]
Type=oneshot
ExecStart=%h/towncal-venv/bin/towncal run
```

`~/.config/systemd/user/towncal.timer`:

```
[Unit]
Description=Update the towncal calendars a few times a day

[Timer]
OnCalendar=*-*-* 06,11,16,21:17:00
RandomizedDelaySec=5min
Persistent=true

[Install]
WantedBy=timers.target
```

```
systemctl --user daemon-reload
systemctl --user enable --now towncal.timer
loginctl enable-linger            # so that it also runs while you are not logged in
journalctl --user -u towncal      # the output of the runs
```

Exit codes: 0 all good (also when another run holds the lock), 1 a source failed (the rest was
still written), an entry or the calendar file could not be written, or a safety limit held the writes back,
2 the CalDAV server, its password or a calendar file that cannot be read, 3 an invalid config, an
unexpected error, no command, or a command line that towncal does not understand. The reason is in a `level=warn` or
`level=crit` line, for the command line in plain words.

## A calendar in a file

Without a CalDAV server, give the calendar a `file` in place of `collection`:

```toml
[[calendar]]
name = "mytown"
display_name = "My Town"
timezone = "America/Chicago"
file = "/var/www/html/calendars/mytown.ics"
```

`towncal run` keeps that file up to date, with the same filters, merging, cancellations, time zones and
safety rules as on a server, `mirror_delete` included. `caldav_url` and the password are only needed when
another calendar of the config has a `collection`; a calendar has one of the two, never both.

- **Subscribe to it**: put the file into a folder that your web server serves and add its address in the
  calendar app ("subscribe", "from URL"). The app looks for changes by itself, often only once a day.
  Whoever knows the address can read the calendar. [The calendar on your phone](docs/phone.md) has the steps for
  iPhone and Android.
- **Import it**: most calendar programs can import the file. That is a copy of this moment, later changes
  do not reach it.

The folder must exist, and towncal must be allowed to write in it: it writes a new file next to the old one
and then swaps them. The file keeps the rights and the group you give it. Do not edit events in it; to
start again, delete the file and run towncal. `adopt_feed_uids` does not apply to a file.

## Safety rules

These are built in. [The long form](docs/how-it-works.md#safety-rules) has the details and the log lines.

- towncal never deletes an event, unless you switch on `mirror_delete` for a calendar.
- It writes only its own entries. What you add to the calendar yourself is left alone.
- Past events stay as they are, except for the last days that you name with `past_days`.
- A source that fails or is suddenly empty changes nothing in the calendar.
- When a run wants to change more than the limit, it writes nothing and tells you. Look at the changes, and when
  they are right, raise the limit for one run (["Over the limit"](docs/how-it-works.md#over-the-limit)).
- It never overwrites a change that it has not seen, and a calendar file is replaced in one step.
- It reads sources only at public `http` and `https` addresses, unless you allow a private one.

## Tests

```
python3 -m unittest discover -s tests
```

`tests/test_mirror_delete.py` has one test per `mirror_delete` guard.

The tests need no network: the sources are served by a fake transport with made-up pages in the
shapes the real platforms use, and CalDAV by an in-memory server behind the real client.
`tests/test_radicale_integration.py` also runs provision and syncs against a real, throwaway
Radicale on a free local port when the `radicale` package is installed; otherwise it is skipped.
The configs in `examples/` are tested as they are, each against the calendar that it has to give.
`tests/test_fake_machines.py` runs towncal as a program of its own against a fake town and a fake CalDAV server on free
local ports, which fail in the ways that real ones do.
`tests/fixtures/` has the made-up feeds and calendars of the tests that are better read as a file.

## License

GNU General Public License, version 3 or (at your option) any later version: see `LICENSE`. There
is no warranty. Copyright (C) 2026 philymaniz.

## How it was made

towncal was written with an AI coding assistant (Claude, by Anthropic) at the author's direction.
The author reviewed it. The calendar of the author's own town is kept by the private program that
towncal was made from. towncal itself is checked by its tests and by reading real sites.

Security problems: see `SECURITY.md`. Contributions: `CONTRIBUTING.md`.

## Disclaimer

This is an independent project. It is not affiliated with, endorsed or supported by CivicPlus,
The Events Calendar / StellarWP, LibraryMarket, Wix or the Radicale project. Their names are used
only to say which platforms towncal can read. You are responsible for how you use it: respect each
site's terms of use and robots.txt and keep the default request pacing.
