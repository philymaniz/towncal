# Examples to try

Three configs with made-up websites. You can try towncal with them on your own computer without a calendar server, and
your own calendars are not touched.

| Config | What it reads | What it shows |
|---|---|---|
| [town.toml](town.toml) | The event page of a town and the feed of its chamber of commerce | An event of both sites becomes one entry, and meetings are left out |
| [library.toml](library.toml) | The event feed of a library (JSON) | Only the story times are taken |
| [team.toml](team.toml) | The schedule of a team (iCalendar) | A game that leaves the schedule leaves the calendar as well (`mirror_delete`) |

towncal reads only websites, so a small web server on your computer stands in for them. In the folder that `git clone`
made, start it in one terminal and leave it running:

```
python3 -m http.server --bind 127.0.0.1 --directory examples/feeds 8000
```

In another terminal, in the same folder:

```
mkdir ~/towncal-example
python3 towncal.py --config examples/town.toml run
python3 towncal.py --config examples/library.toml run
python3 towncal.py --config examples/team.toml run
```

The three runs end with these lines, each followed by the name of its calendar file:

```
Exampleton Events: 3 events added, 0 changed, 0 as before.
Story times: 2 events added, 0 changed, 0 as before.
Exampleton Otters: 4 events added, 0 changed, 0 as before.
```

The calendars are in `~/towncal-example`. Open one with your calendar program, or compare it with the same file in
`examples/expected`. Only the lines `DTSTAMP`, `CREATED`, `LAST-MODIFIED`, and `PRODID` may differ.

Now change something in `examples/feeds`, such as the time of a game, and run towncal again. Only that entry changes.
(A change in `town-events.html` takes up to three hours, because towncal keeps a copy of a web page for that long.)

To clean up, stop the web server with Ctrl-C and delete the folder `~/towncal-example`.

## With a CalDAV server, and with faults

`python3 tests/fake_machines.py` starts two stand-ins on your computer: a fake town with the same feeds, and a fake
CalDAV server. It prints the two commands that write the three calendars to that server. Then it takes orders, such as
`team-schedule.ics changed`, `library-events.json 500`, or `caldav password`, so that you can see what towncal does when
a site or the server has a fault. `show` lists the entries on the server, `help` lists the orders, and Ctrl-D ends it
and removes everything.

## Notes

If port 8000 is taken, use another number in the command and in the addresses of the config. A config for real websites
starts from [towncal.example.toml](../towncal.example.toml), not from these files.
