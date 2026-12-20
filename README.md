# towncal

**Your community's events, in your own calendar.** One file, no dependencies, no cloud, no
database, no Docker.

Keep the public events of your town, its library and its local organizers in one calendar of your
own. towncal reads the event pages those sites already publish, keeps the events you care about
(festivals, concerts, story times; not board meetings or garbage schedules), merges the same event
announced by several sites into one entry, and writes the result to a dedicated calendar on your
CalDAV server. Subscribe to that calendar from your phone and the town's events are simply there.

**Sports schedules too.** towncal is just as handy for sports. Most rec league sites (hockey,
soccer, softball and so on) publish each team's schedule as an iCalendar feed, and so do
professional leagues and their teams. Add every team you play on or follow as an `ics_feed` source
and all the games are in one calendar (or one calendar each), for you, your family and your
teammates to subscribe to. Set `past_days` and the final score added to a game's title still
arrives after the game; switch on `mirror_delete` and a game that is removed or rescheduled does
not linger (see "Supported sources" and "Mirror calendars").

- One Python file, standard library only (Python 3.11+), POSIX (Linux, BSD, macOS).
- Tested on: Ubuntu 24.04 with Python 3.12 (unit tests, offline runs) and Radicale 3.9 as the
  CalDAV server (integration test); the CI runs the unit tests on Python 3.11, 3.13 and 3.14. Other POSIX systems and CalDAV servers should work but have
  not been tested yet; reports are welcome.
- Run it from cron or a systemd timer, a few times a day.
- It only adds and updates its own entries. It never deletes anything, unless you switch on the
  opt-in special case `mirror_delete` for a calendar (see "Mirror calendars").

```
towncal run --dry-run     # fetch, plan, print what would change; writes nothing (also before provision)
towncal provision         # create the calendar collection on the CalDAV server
towncal run               # fetch and write the changes
towncal status            # last runs, per-source health
```

## How it works

1. **Fetch** each source politely: robots.txt is obeyed (also `Crawl-delay`), one request at a time
   per site with at least `min_delay` seconds (default 3) between them, conditional GET (ETag /
   Last-Modified) with a local cache, 3 tries on network errors, and a `429` / `503` with
   `Retry-After` stops that site for at least 10 minutes. A failing source is retried after 1, 2,
   4 ... 24 hours. The User-Agent says what the client is (`towncal/<version>`; set your own
   contact in `user_agent` if you like).
2. **Parse** into occurrences, one per day. A multi-day event becomes one entry per day, with that
   day's hours when they are published ("3pm-8pm" both days). A date without a time becomes an
   all-day entry that says "Time not announced". Nothing is guessed. A JSON-LD date without a time
   (`"startDate": "2026-12-19"`) is an all-day entry too. Every schema.org `Event` on a page counts
   (also subtypes such as `MusicEvent`, and `@graph` lists).
3. **Filter** with the title and category regexes of the config.
4. **Merge**: the same event published by several sources (same day, similar title, times within
   3 hours, places that share a significant word or one side without a place) becomes one entry.
   The source with the highest `priority` (usually the organizer) wins for each field; the others
   fill in what is missing. Two same-title sessions at different venues stay two entries. An
   event is matched to an entry already in the calendar the same way. Each merge is logged as an
   info line `merge key=... into=... score=...`. Rain dates are attached to their event.
5. **Write** over CalDAV: new entries with `If-None-Match: *`, changes with `If-Match: <etag>`. An
   entry is rewritten only when its content changes. The UID is fixed for life, so a moved or
   renamed event is updated, not duplicated. No alarms are ever added. A JSON-LD event is known by
   its own `url` or `@id`, else by the full page URL; when that only matches a past entry, a
   future date is a new entry (next year's edition on the same page), and the past one stays.

## Safety rules

These are built in, not settings (the one exception is the opt-in `mirror_delete`, see "Mirror
calendars"):

- **Never deletes.** An event that disappears from a source is only counted as `missing`. A
  cancellation is shown only when a source says so: the title gets `CANCELLED: ` and the status
  `CANCELLED` (postponed: `POSTPONED: ` and `TENTATIVE`).
- **Writes only its own items**: only to `<collection>/<32 hex>.ics` inside the configured
  collection, and only to items that carry its marker property `X-EVENT-SYNC-KEYS`. Entries you
  add to the calendar yourself are left alone.
- **Past events are frozen**: they are not rewritten.
- **A failed or empty source changes nothing**: entries that depend on it are held as they are. A
  source that suddenly returns under 30% of its usual number of items is reported
  (`source_suspicious`). Set `allow_empty = true` for a source that is often empty. One exception:
  when a working source of higher priority than every failed source of an entry says *cancelled*
  or *postponed*, only the status of the stored entry changes; the failed source's details stay.
- **Change-count limits**: more planned writes than `max_changes_per_run` (default 60; the first
  import `max_initial_import`, default 200) means no writes at all and a `too_many_changes`
  warning. After checking why: `towncal run --force`.
- **If-Match / If-None-Match on every write**: towncal never overwrites a change it has not seen.
- One run at a time (a lock file in the state directory); the CalDAV password is never printed or
  logged.
- **Untrusted URLs**: only `http` and `https` URLs are accepted (in the config and when fetching).
  A host that resolves to a loopback, private, link-local or other non-public address is refused,
  also as a redirect target, unless you list it in `allow_private_hosts` (the CalDAV server is a
  separate client and may be local). Sitemap pages are read only on the sitemap's own host, The
  Events Calendar paging stays on its site, and the numbers of pages and events are capped.
  `URL` properties are written only for valid http(s) URLs. The address actually connected to is
  checked too, so a host whose DNS answer changes between the check and the connection is still
  refused (NAT64 addresses `64:ff9b::/96` are judged by their IPv4 part).
- **Bounded work**: an HTML page over `max_page_bytes` (2 MiB) is not read, HTML is parsed in
  linear time, an event that spans more than 31 days is skipped (`parse_errors`), and no request
  starts after `run_deadline_minutes` (45), so a run never holds the lock for hours.
- **Clean text**: control and line-separator characters from a source become spaces in the
  calendar and escapes in the log, so source text cannot add properties or log lines.
- An entry at a href that is not `<32 hex>.ics` (made by another client or renamed by the server)
  is never written: warning `foreign_href`, the run goes on.
- `caldav_url` must be `http` or `https`; plain `http` (the password in clear) only to a loopback
  host, unless `allow_insecure_caldav = true`.

As a second barrier, give towncal a CalDAV account of its own that can write only this one
calendar (on Radicale: a `[rights]` section for that user and collection).

## Supported sources

towncal reads five kinds of event sources. Many town halls, libraries and chambers of commerce use
one of these platforms, and many teams, clubs and schools publish a plain iCalendar feed. To find out which, open the site's events page and look at the URL and the
page source.

| `type` | Platform | How to recognise it and what to put in the config |
|---|---|---|
| `civicplus_calendar` | CivicPlus municipal websites | The calendar is at `https://<town site>/Calendar.aspx`; the filter list shows the calendars (each has a `CID` number, visible in the URL when you pick one, e.g. `Calendar.aspx?CID=25`). Set `base_url` to the site's root and list the wanted calendars under `[calendar.source.categories]` as `CID = "name"`. towncal reads the month list views (`Calendar.aspx?CID=..&view=list&month=..&year=..`) and, with `detail_pages = true`, each event's detail page for the place, address and description. Leave out the meeting and holiday calendars. |
| `jsonld_sitemap` | Any site whose event pages carry schema.org `Event` data (Wix event pages, many WordPress and Squarespace sites) | View the source of one event page and look for `<script type="application/ld+json">` with `"@type": "Event"`. Then find the sitemap that lists the event pages: start at `https://<site>/sitemap.xml` (often an index; on Wix it is `event-pages-sitemap.xml`). Set `sitemap_url` to it. Pages are refetched only when the sitemap's `lastmod` changes or after `page_max_age_hours`. |
| `tribe_events` | WordPress with The Events Calendar (StellarWP) | `https://<site>/wp-json/tribe/events/v1/events` returns JSON. Set `base_url` to the site's root. Some sites label local times as UTC; keep `times_are_local = true` unless the times come out wrong. |
| `ics_feed` | Any plain iCalendar (`.ics`) subscription feed: sports schedules, school calendars, club calendars | The "subscribe" or "add to calendar" link of the site (`webcal://` becomes `https://`). Set `feed_url`. Each VEVENT becomes an entry: start and end (time zones, UTC, all-day dates; an all-day event over several days becomes one entry per day), title, place, link, description and `STATUS:CANCELLED`. Repeating events (RRULE) are expanded inside the horizon; see below. |
| `librarycalendar_json` | LibraryMarket LibraryCalendar (many public libraries) | Event pages look like `https://<name>.librarycalendar.com/event/<id>` (or the library's own domain). The JSON feed is `/events/feed/json` on the same host. Set `feed_url`, and `include_program_types` to the program types you want (the names shown in the site's filter). |

**Repeating events in `ics_feed`.** A series is expanded in its own time zone inside today and
`horizon_days` (FREQ DAILY, WEEKLY, MONTHLY and YEARLY with INTERVAL, COUNT, UNTIL, BYDAY with
ordinals, BYMONTHDAY, BYMONTH; EXDATE, RDATE and changed or cancelled single instances via
RECURRENCE-ID), at most 500 instances per series. Each instance is its own entry with the key
`<source id>:<UID>/<YYYYMMDD>`, so merging, cancellations and the frozen past work as for every
other source. A rule with other parts (BYSETPOS, BYHOUR, HOURLY and so on) is not guessed: that
event is counted as a parse error and logged.

**Why not the iCal feeds?** CivicPlus and The Events Calendar also offer plain iCal exports, and
those are fine to subscribe to directly if they give you what you need. towncal reads the richer
sources because they carry what the feeds lose or garble: one entry per day with that day's hours
for multi-day events, the place and address from the detail page, the category for filtering,
the organizer's own page for its own events, cancellation and postponement marks, and rain dates.
It also needs one stable key per event to merge several sites into one entry and update it in
place. Some sites block their iCal export in robots.txt, and towncal respects that.

Please respect each site's terms and robots.txt, keep the default request pacing (`min_delay`,
the cache and the default run frequency of a few times a day), and stop if a site asks you to.

## Install

```
pip install .                       # from a checkout; installs the console script towncal
# or simply copy towncal.py anywhere and run: python3 towncal.py --help
mkdir -p ~/.config/towncal
cp towncal.example.toml ~/.config/towncal/towncal.toml
printf '%s\n' 'the-caldav-password' > ~/.config/towncal/caldav.pass
chmod 600 ~/.config/towncal/caldav.pass
```

Edit the config: put in your CalDAV server and user, the collection, your town's time zone and
your own sources (the example's towns and example.org / example.com URLs are made up). Then:

```
towncal run --dry-run       # check what it finds; repeat after each filter change
towncal provision           # create the calendar (a dry run plans against it as empty before)
towncal run
```

Cron example (four runs a day, at minute 17 so not on the hour):

```
17 6,11,16,21 * * *  towncal run
```

Exit codes: 0 all good (also when another run holds the lock), 1 a source failed (the rest was
still written) or a safety limit held the writes back, 2 password or CalDAV problem, 3 an
invalid config or an unexpected error (one `level=crit crashed` line on stderr).

## Configuration

Default path: `$TOWNCAL_CONFIG`, else `$XDG_CONFIG_HOME/towncal/towncal.toml`, i.e.
`~/.config/towncal/towncal.toml`. Override with `--config FILE`. `towncal.example.toml` is a
commented example with every setting.

### `[global]`

| Key | Default | Meaning |
|---|---|---|
| `caldav_url` | (required) | Base URL of the CalDAV server, e.g. `http://127.0.0.1:5232` |
| `caldav_user` | (required) | CalDAV user name |
| `password_file` | none | File with the password (first line). Refused if the group or others can read or write it |
| `password_env` | `TOWNCAL_PASSWORD` | Environment variable with the password, used when there is no `password_file` |
| `state_dir` | `$XDG_STATE_HOME/towncal` (`~/.local/state/towncal`) | `state.json`, the HTTP cache and the lock file |
| `user_agent` | `towncal/<version>` | User-Agent sent to the sources and the CalDAV server |
| `timeout` | 30 | Seconds per HTTP request |
| `min_delay` | 3 | Minimum seconds between two requests to one site (robots.txt `Crawl-delay` wins if longer) |
| `source_alert_after` | 4 | Consecutive failures of a source before a `warn` line (then every 4th) |
| `caldav_alert_after` | 2 | Consecutive runs without the CalDAV server before a `warn` line |
| `allow_insecure_caldav` | false | Allow a plain `http` `caldav_url` to a host that is not loopback (the password travels in clear) |
| `run_deadline_minutes` | 45 | No request starts after this many minutes of a run |
| `cache_max_age_days` | 30 | HTTP cache files not refreshed for this long are removed after each run |
| `allow_private_hosts` | `[]` | Source hosts that may resolve to a private or local address (an intranet site) |
| `syslog` | false | Also send the log lines to the local syslog (not in `--dry-run` or `status`) |
| `syslog_tag`, `syslog_facility` | `towncal`, `user` | Syslog identity and facility |

### `[[calendar]]` (one per town)

| Key | Default | Meaning |
|---|---|---|
| `name` | (required) | Short name, `[a-z0-9-]`; used by `--calendar` and in the state |
| `collection` | (required) | Collection path on the server, at least two segments, e.g. `/towncal/mytown-events/` |
| `display_name` | (required) | Calendar name shown in clients |
| `description`, `color` | empty, `#2E7D32FF` | Set by `provision` |
| `timezone` | (required) | IANA time zone of the town, e.g. `America/Chicago`, `Europe/Berlin` |
| `horizon_days` | 400 | How far ahead events are taken |
| `match_threshold` | 0.6 | Title similarity at which two sources' events on one day are one event |
| `match_ignore_words` | `[]` | Words left out of that comparison (the town's name, which is in every title) |
| `max_changes_per_run` | 60 | Write limit per run (see "Safety rules") |
| `max_initial_import` | 200 | Write limit when the calendar holds no entries of towncal's yet (also a takeover run, see below) |
| `default_duration_minutes` | 60 | Length of an event with a start time but no end |
| `rain_date_pattern` | `(?i)\s*[-:]?\s*\brain date\b.*$` | Title part that marks a rain date |
| `past_days` | 0 | The last N days are read and kept current too (a score added to a game's title after it was played); older entries stay frozen. 0..3660 |
| `mirror_delete` | false | **Special case, deletes.** See "Mirror calendars" |
| `adopt_feed_uids`, `adopt_any_file_name` | false | Taking over an older importer's items, see below |

`[calendar.filters]`: `exclude_title`, `include_title` (wins over exclude) and `exclude_category`,
lists of Python regexes. Each source may add its own `exclude_title` / `include_title` /
`exclude_category`.

### `[[calendar.source]]`

Common keys: `id` (`[a-z0-9-]`, unique in the calendar, part of each item's key; do not change it
later), `name`, `type`, `priority` (higher wins in a merge), `organizer`, `enabled` (default
true), `allow_empty` (default false), `max_events` (2000: a source that yields more counts as
failed), `max_page_bytes` (2 MiB: a longer HTML page is not read).

| Type | Keys |
|---|---|
| `civicplus_calendar` | `base_url`, `[calendar.source.categories]` (`CID = "name"`), `months_ahead` (4), `detail_pages` (true), `detail_max_age_hours` (72), `website` |
| `jsonld_sitemap` | `sitemap_url`, `page_max_age_hours` (12), `skip_lastmod_older_than_days` (400), `use_offers` (false: take the price from `offers`), `use_description` (true), `allowed_hosts` (other hosts whose pages the sitemap may list; default none), `max_pages` (300 per run), `max_events_per_page` (50). Sitemap indexes and `.gz` sitemaps are not read: use the plain `urlset` sitemap |
| `tribe_events` | `base_url`, `times_are_local` (true), `max_pages` (5) |
| `librarycalendar_json` | `feed_url`, `include_program_types` (empty = all), `venue`, `address` (used when an event names only the branch) |
| `ics_feed` | `feed_url`, `site_url` (link for events without their own URL), `max_feed_bytes` (5 MiB), `use_description` (true), `keep_alarms` (false: copy up to three relative display alarms such as `TRIGGER:-PT15M`), `keep_uids` (false, see below), `robots_unavailable_ok` (false: a robots.txt that answers 5xx or not at all counts as no rules; some feed hosts serve only the feed paths; a robots.txt that exists is always obeyed) |

**Taking over a calendar that another importer filled.** If a collection already holds the
feed's events, written by a simple importer as `<feed UID>.ics` with the feed's UIDs, set
`keep_uids = true` on the source and `adopt_feed_uids = true` on the calendar. A new event then
keeps the feed's UID and file name, and an existing item with that UID at exactly `<UID>.ics` is
taken over in place (conditional PUT on its ETag, SEQUENCE + 1, logged as `adopt`) instead of
being written twice. An item with that UID under another name, or two items with it, are never
touched (logged as `feed_uid_taken` / `feed_uid_ambiguous`). Items that are not in the feed stay
as they are. Run `towncal run --dry-run` first and stop the old importer before the real run: one
writer per calendar.

If the old importer used other file names than `<UID>.ics`, set `adopt_any_file_name = true` as
well: an item with the feed's UID under any plain file name directly in the collection is then
taken over in place (still only when exactly one item has that UID).

## Mirror calendars (`mirror_delete`)

`mirror_delete = true` on a calendar is a special case for a calendar that must show exactly what
its sources list, for example a published team schedule from which games are removed. It is off
by default; leave it off for a normal town calendar. With it on, an entry that towncal made and
that no source lists any more is **deleted** (conditional DELETE on its current ETag), but only:

- in a run in which every source of the calendar was fetched and read fine: none failed, was
  skipped by its back-off, is disabled, came back empty, had parse errors or dropped suspiciously,
  and the run is not `--offline`. Otherwise the deletes wait for a good run (an info line
  `mirror_delete_held` says why);
- for its own entries (with `X-EVENT-SYNC-KEYS`), never for items another client made;
- for entries from today on, or within `past_days`; older history is frozen and never deleted;
- within `max_changes_per_run`, counted together with the writes.

`towncal run --dry-run` lists each delete as `WOULD DELETE ...`; a real run prints `DELETE ...`
and logs an info line `delete calendar=... uid=... day=... title=[...]` for each. Every run of
such a calendar prints a warning on stderr and logs an info line `mirror_delete calendar=... on`.
To stop deleting, remove the key or set it to false.

## Logging

Every line goes to stderr as `towncal: level=<ok|info|warn|crit> <event> key=value ...`; a summary
line per calendar ends each run. With `syslog = true` the same lines also go to the local syslog
(not during `--dry-run` or `status`). `towncal run` prints the planned and written changes to
stdout. Point your monitoring at `level=warn` and `level=crit`.

## CalDAV servers

Used with [Radicale](https://radicale.org/) 3. towncal uses plain CalDAV (PROPFIND, MKCALENDAR,
PROPPATCH, REPORT calendar-query, PUT with If-Match / If-None-Match), so other servers should work;
reports are welcome (`CONTRIBUTING.md`).

## Tests

```
python3 -m unittest discover -s tests
```

`tests/test_mirror_delete.py` has one test per `mirror_delete` guard.

The tests need no network: the sources are served by a fake transport with made-up pages in the
shapes the real platforms use, and CalDAV by an in-memory server behind the real client.
`tests/test_radicale_integration.py` also runs provision and syncs against a real, throwaway
Radicale on a free local port when the `radicale` package is installed; otherwise it is skipped.

## License

GNU General Public License, version 3 or (at your option) any later version: see `LICENSE`. There
is no warranty. Copyright (C) 2026 philymaniz.

## How it was made

towncal was written with an AI coding assistant (Claude, by Anthropic) at the author's direction.
The author reviewed it and runs it for their own town's calendar; the tests and that daily use are
what it is checked against.

Security problems: see `SECURITY.md`. Contributions: `CONTRIBUTING.md`.

## Disclaimer

This is an independent project. It is not affiliated with, endorsed or supported by CivicPlus,
The Events Calendar / StellarWP, LibraryMarket, Wix or the Radicale project. Their names are used
only to say which platforms towncal can read. You are responsible for how you use it: respect each
site's terms of use and robots.txt and keep the default request pacing.
