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
towncal discover URL      # which source types fit a website? prints config blocks to paste
```

## How it works

1. **Fetch** each source politely: robots.txt is obeyed (also `Crawl-delay`; the one exception is a
   calendar address for which you set `robots_disallow_ok`, see "Google calendars"), one request at a time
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

Many town halls, libraries and chambers of commerce use one of these platforms, and many teams, clubs
and schools publish a plain iCalendar feed. To find out which, let towncal look:

```
towncal discover https://www.example.gov/          # --timezone ZONE if it is not America/New_York
```

It reads the page (from a home page also up to three of its calendar pages), tries the types that fit
with one short read each, and prints a `[[calendar.source]]` block for each one that works, with the
number of events and a few titles. It needs no config and changes nothing. Compare the titles with the
site before you paste a block. It obeys robots.txt and the pause that a site asks for, so it can take a
few minutes. It does not know `mlb_schedule`, `nhl_schedule` and `nps_events`, and it cannot see what a page builds
with scripts only. When it finds nothing, open the site's events page and look at the URL and the page
source:

| `type` | Platform | How to recognise it and what to put in the config |
|---|---|---|
| `civicplus_calendar` | CivicPlus municipal websites | The calendar is at `https://<town site>/Calendar.aspx`; the filter list shows the calendars (each has a `CID` number, visible in the URL when you pick one, e.g. `Calendar.aspx?CID=25`). Set `base_url` to the site's root and list the wanted calendars under `[calendar.source.categories]` as `CID = "name"`. towncal reads the month list views (`Calendar.aspx?CID=..&view=list&month=..&year=..`) and, with `detail_pages = true`, each event's detail page for the place, address and description. Leave out the meeting and holiday calendars. |
| `jsonld_sitemap` | Any site whose event pages carry schema.org `Event` data (Wix event pages, many WordPress and Squarespace sites) | View the source of one event page and look for `<script type="application/ld+json">` with `"@type": "Event"`. Then find the sitemap that lists the event pages: start at `https://<site>/sitemap.xml` (often an index; on Wix it is `event-pages-sitemap.xml`). Set `sitemap_url` to it. Pages are refetched only when the sitemap's `lastmod` changes or after `page_max_age_hours`. |
| `tribe_events` | WordPress with The Events Calendar (StellarWP) | `https://<site>/wp-json/tribe/events/v1/events` returns JSON. Set `base_url` to the site's root. Some sites label local times as UTC; keep `times_are_local = true` unless the times come out wrong. |
| `ics_feed` | Any plain iCalendar (`.ics`) subscription feed: sports schedules, school calendars, club calendars | The "subscribe" or "add to calendar" link of the site (`webcal://` becomes `https://`). Set `feed_url`. Each VEVENT becomes an entry: start and end (time zones, UTC, all-day dates; an all-day event over several days becomes one entry per day), title, place, link, description and `STATUS:CANCELLED`. Repeating events (RRULE) are expanded inside the horizon; see below. |
| `librarycalendar_json` | LibraryMarket LibraryCalendar (many public libraries) | **Refused by the platform by default:** its robots.txt (seen December 2026, the same file at each of the few sites looked at) lets in named search engines and link previews only, and towncal obeys it, so expect this type to fail with "robots.txt disallows". It works only for a library whose robots.txt permits it. Event pages look like `https://<name>.librarycalendar.com/event/<id>` (or the library's own domain). The JSON feed is `/events/feed/json` on the same host. Set `feed_url`, and `include_program_types` to the program types you want (the names shown in the site's filter). |
| `communico` | Communico (public libraries) | The events page is at `https://<name>.libnet.info/events`. Set `base_url` to `https://<name>.libnet.info`. For one branch only: `only_venue = ['(?i)^north branch']`. |
| `bibliocommons` | BiblioCommons (public libraries) | The events page is at `https://<client>.bibliocommons.com/events`. Set `client`. A big library has hundreds of events a week: use `only_venue` for your branch and a small `days_ahead`. Some libraries refuse programs; leave those alone. |
| `localist` | Localist (universities, city guides) | `https://<site>/api/2/events` returns JSON. Set `base_url` to the site's root. An event over several days becomes one entry per day. |
| `nps_events` | US National Park Service: the programs, tours and walks of any national park | Needs your own free API key, see "National parks" below. Set `park_codes` to the four letters in the park's address: `https://www.nps.gov/acad/` is `['acad']`. |
| `revize_calendar` | Revize municipal websites | The page source names `revize.com` and has a line `RZ.webspace = "<name>"`. Set `base_url` to the site's root and `webspace` to that name. The whole calendar, with its past, comes as one file (some megabytes on an old site). |
| `libcal` | LibCal by Springshare (public and university libraries) | The calendar is at `https://<name>.libcal.com/`. Set `base_url` to that address. All public calendars of the library are read; for one of them set `calendar_id` to its number (the `cal[]=` or `cid=` number in the links of the calendar page). For one branch: `only_venue = ['(?i)^central']`. The staff contact and the number of free seats are not copied. |
| `assabet` | Assabet Interactive (public libraries, mostly New England) | The calendar is at `https://<client>.assabetinteractive.com/calendar/`. Set `client`. One page is read per month. |
| `recdesk` | RecDesk (town recreation departments) | The calendar is at `https://<client>.recdesk.com/Community/Calendar`. Set `client`. Taken are the programs (classes, trips, camps). Bookings of halls and fields can carry the names of private people and are left out; the log line `recdesk_skipped` shows their letters, and `event_types = ['P', 'X']` would add type `X`. Private items and items of a member are never taken. |
| `apptegy` | Apptegy (websites of schools and school districts) | The page source of the school's events page names `thrillshare.com/api/v4/o/<number>/cms/events`; `towncal discover` finds the number. Set `organization` to it and `website` to the events page (the events have no pages of their own). |
| `mlb_schedule` | Major League Baseball, one team | Set `team` to the team's number: open `https://statsapi.mlb.com/api/v1/teams?sportId=1` in a browser and look for its `id` (Boston is 111). The service is for personal, non-commercial use. Home games only: `only_venue = ['^Fenway Park$']`. |
| `nhl_schedule` | National Hockey League, one team | Set `team` to the team's three letters as in its scores ("BOS"). |
| `jsonld_page` | Any events page that carries the schema.org `Event` data of all its events | As for `jsonld_sitemap`, but the data is in the source of the list page itself. Set `page_url`. Only that one page is read. |
| `rss_feed` | RSS and Atom feeds whose items are events | Set `feed_url`. See "Feeds and open data" below for where the day of the event comes from. |
| `json_feed` | Any address that answers with a JSON list of events, for example open-data portals (Socrata, ArcGIS) | Set `url` and name the fields. See "Feeds and open data" below. |

**Public meetings** (council, committees, boards) come from platforms of their own. Give them a
calendar of their own without the example filters: those leave out everything called a meeting.
Every entry has the category "Public meeting", and a cancelled meeting is marked as cancelled. To
follow only some boards, use `only_title`, for example `only_title = ['(?i)council', '(?i)school board']`.

| `type` | Platform | How to recognise it and what to put in the config |
|---|---|---|
| `legistar` | Legistar (Granicus) | The meeting calendar is at `https://<client>.legistar.com/Calendar.aspx`. Set `client`. A few towns answer only with an access token; those cannot be read. |
| `civicclerk` | CivicClerk (CivicPlus) | The meeting portal is at `https://<client>.portal.civicclerk.com`. Set `client`. The entries link to the portal, not to the single meeting. |
| `escribe` | eSCRIBE | The meeting calendar is at `https://pub-<client>.escribemeetings.com`. Set `client` (without `pub-`). |
| `iqm2` | IQM2, also called Accela Meeting Portal | The meeting calendar is at `https://<client>.iqm2.com/Citizens/Calendar.aspx`. Set `client`. These sites ask for 60 seconds between two requests, so the source takes a minute. |
| `ics_feed` | Municode Meetings (CivicPlus) | The meeting calendar is at `https://<client>.municodemeetings.com/calendar`. Set `feed_url = "https://<client>.municodemeetings.com/calendar/ical/%2A/calendar.ics"`. The feed has no end times, and its entries do not get the category "Public meeting". Some towns have only a table on that page and no feed. |

**Repeating events in `ics_feed`.** A series is expanded in its own time zone inside today and
`horizon_days` (FREQ DAILY, WEEKLY, MONTHLY and YEARLY with INTERVAL, COUNT, UNTIL, BYDAY with
ordinals, BYMONTHDAY, BYMONTH, BYSETPOS for monthly and yearly rules; BYDAY with DAILY or with BYMONTHDAY narrows the days; EXDATE, RDATE and changed or cancelled single instances via
RECURRENCE-ID), at most 500 instances per series. Each instance is its own entry with the key
`<source id>:<UID>/<YYYYMMDD>`, so merging, cancellations and the frozen past work as for every
other source. A rule with other parts (BYHOUR, BYWEEKNO, HOURLY and so on) is not guessed: that
event is counted as a parse error and logged.

**Feeds and open data.** `rss_feed`: the publishing date of a feed item is normally not the day of
the event, so towncal looks for a field with the event's own date (`startdate`, `dtstart`,
CivicPlus' `EventDates` and similar). When a feed has none, the run says so and you set
`date_from`: `"title"` ("Dec 24, 2026: Concert"), `"description"` (Trumba: the text starts with the
date), `"published"` (Localist: the publishing date is the event's) or the name of another field.
A date in a text needs its year; an item without one is counted as a parse error, never guessed.
"Ongoing through ..." items are left out.

`json_feed`: `url` may contain `{today}` and `{horizon}` (they become dates like `2027-01-31`; write
a blank as `%20`, `>` as `%3E` and `'` as `%27`), `items` is the path to the list (`"features"` for ArcGIS, leave it out when the
answer is the list), and `[calendar.source.fields]` names the fields. Paths are split at dots, so a
key with a dot in its name cannot be named:

```toml
[[calendar.source]]
id = "city-permits"
name = "City events (open data)"
type = "json_feed"
url = "https://data.example.gov/resource/abcd-1234.json?$limit=1000&$where=start_date%3E%27{today}%27"
[calendar.source.fields]
id = "event_id"                     # leave it out when there is none: title and start are the key
title = "event_name"
start = ["event_date", "start_time"] # one field, or a day and a clock time
end = ["event_date", "end_time"]
venue = "location.name"             # a path with dots; "places.0.name" = the first of a list
```

The other fields are `all_day`, `address`, `description`, `category`, `url`, `status`, `cancelled`,
`cost`, `organizer` and `registration_url`. Dates may be ISO text, seconds or milliseconds since
1970, or readable text with a year. A start at midnight without an end, or with an end at midnight
or 23:59, is an all-day entry. Do not map fields with a person's name, phone number or mail address.
If the log says `duplicate_ids`, the id is not unique per day: write `id = ["event_id", "event_date"]`.

**National parks.** `nps_events` reads the events of the
[National Park Service API](https://www.nps.gov/subjects/developer/). Get a free key there (it asks
for a name and a mail address), write it into a file that only you can read, and name the file:

```toml
[[calendar.source]]
id = "acadia"
name = "Acadia National Park"
type = "nps_events"
park_codes = ["acad"]                    # several parks: ["acad", "bost"]
api_key_file = "~/.config/towncal/nps.key"   # chmod 600; or api_key_env = "NAME_OF_A_VARIABLE"
```

The key is sent to the API only, never logged and never accepted in the config itself. Without a
working key only this source fails. A tour at 10 and at 2 becomes two entries a day, and a big park has
hundreds of them a week: use `only_title`, `only_category` or a small `days_ahead`. The categories are
the park's event types ("Guided Tour", "Talk"); the filters also see its tags. The contact person of
an event is not copied.

**Google calendars.** Many clubs and towns keep a public Google calendar. Its iCal address
(`https://calendar.google.com/calendar/ical/<calendar id>/public/basic.ics`) works in every calendar
program, but Google's robots.txt refuses all of `calendar.google.com` to programs that crawl the web.
towncal therefore does not read it, unless you decide for this one address that towncal reads it for
you as your calendar program would:

```toml
type = "ics_feed"
feed_url = "https://calendar.google.com/calendar/ical/.../public/basic.ics"
robots_disallow_ok = true
```

The setting exists for `ics_feed` only and is off by default; `towncal discover` never uses it. robots.txt
is still read, its `Crawl-delay` and the usual pause are kept, and every run logs a line
`robots_disallow_ok`. Use it only for an address that its owner gives out for subscribing. The "secret
address" of a Google calendar (`.../private-<letters>/basic.ics`) opens the whole calendar to whoever
has it: towncal leaves it out of its entries and its log, but it stands in your config and in the cache,
so keep both private.

**Tried addresses for the general types** (December 2026; each source needs its `id` and `name` too):

| What | Source |
|---|---|
| A Meetup group | `type = "ics_feed"`, `feed_url = "https://www.meetup.com/<group>/events/ical/"` |
| Eventbrite events of a city | `type = "jsonld_page"`, `page_url = "https://www.eventbrite.com/d/<state>--<city>/events/"` (the first page only) |
| Bank holidays in the United Kingdom | `type = "json_feed"`, `url = "https://www.gov.uk/bank-holidays.json"`, `items = "england-and-wales.events"`, `fields = {title = "title", start = "date"}` |
| Rocket launches | `type = "json_feed"`, `url = "https://ll.thespacedevs.com/2.3.0/launches/upcoming/?limit=20&mode=list"`, `items = "results"`, `fields = {id = "id", title = "name", start = "net"}` |
| A college team | `type = "ics_feed"`, `feed_url = "https://<team site>/calendar.ashx/calendar.ics"` (sites by Sidearm Sports) |

**Calendars of WordPress sites.** There are many calendar plugins. `towncal discover` recognises the
two that can be read well:

- *The Events Calendar*: `type = "tribe_events"`.
- *Events Manager*: `type = "ics_feed"`, `feed_url = "https://<site>/events.ics"`. The site gives at most
  its next 50 events (its owner can change that). Look at one entry in summer and one in winter: a site
  whose WordPress is set to a fixed offset such as "UTC+0" instead of a city sends times that are an hour
  off for half of the year.

The feed of *My Calendar* (`/feed/my-calendar-ics/`) holds only the current month and can show dates
that the site has taken out of a series, so it is not recommended. For another plugin look for an iCal
link on the calendar page, or try `towncal discover`.

**Why not the iCal feeds?** CivicPlus and The Events Calendar also offer plain iCal exports, and
those are fine to subscribe to directly if they give you what you need. towncal reads the richer
sources because they carry what the feeds lose or garble: one entry per day with that day's hours
for multi-day events, the place and address from the detail page, the category for filtering,
the organizer's own page for its own events, cancellation and postponement marks, and rain dates.
It also needs one stable key per event to merge several sites into one entry and update it in
place. Some sites block their iCal export in robots.txt, and towncal respects that unless you decide
otherwise for a single address (`robots_disallow_ok`).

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

`[calendar.filters]`: lists of Python regexes. Each source may have the same keys of its own.

| Key | Meaning |
|---|---|
| `exclude_title`, `exclude_category` | An event that matches one of them is left out |
| `only_title`, `only_category`, `only_venue` | Only events that match one of them are taken; `only_venue` looks at the place and the address (one branch of a library). With a list in the calendar and one in the source, an event must match both. An event without a category does not pass `only_category` |
| `include_title` | An event that matches is taken whatever the title and category filters say (not `only_venue`) |

### `[[calendar.source]]`

Common keys: `id` (`[a-z0-9-]`, unique in the calendar, part of each item's key; do not change it
later), `name`, `type`, `priority` (higher wins in a merge), `organizer`, `enabled` (default
true), `allow_empty` (default false), `max_events` (2000: a source that yields more counts as
failed), `max_page_bytes` (2 MiB: a longer HTML page is not read), and the filter keys above.

An event that lasts longer than 31 days (an exhibition, a season) is left out; the log says how many.

| Type | Keys |
|---|---|
| `civicplus_calendar` | `base_url`, `[calendar.source.categories]` (`CID = "name"`), `months_ahead` (4), `detail_pages` (true), `detail_max_age_hours` (72), `website` |
| `jsonld_sitemap` | `sitemap_url`, `page_max_age_hours` (12), `skip_lastmod_older_than_days` (400), `use_offers` (false: take the price from `offers`), `use_description` (true), `allowed_hosts` (other hosts whose pages the sitemap may list; default none), `max_pages` (300 per run), `max_events_per_page` (50). Sitemap indexes and `.gz` sitemaps are not read: use the plain `urlset` sitemap |
| `tribe_events` | `base_url`, `times_are_local` (true), `max_pages` (5) |
| `librarycalendar_json` | `feed_url`, `include_program_types` (empty = all), `venue`, `address` (used when an event names only the branch) |
| `ics_feed` | `feed_url`, `site_url` (link for events without their own URL), `max_feed_bytes` (5 MiB), `use_description` (true), `keep_alarms` (false: copy up to three relative display alarms such as `TRIGGER:-PT15M`), `keep_uids` (false, see below), `robots_unavailable_ok` (false: a robots.txt that answers 5xx or not at all counts as no rules; some feed hosts serve only the feed paths; a robots.txt that exists is still obeyed), `robots_disallow_ok` (false: true reads the `feed_url` although robots.txt refuses it, see "Google calendars") |
| `legistar`, `civicclerk`, `escribe`, `iqm2` | `client` (the town's name in the site's address), `days_ahead` (the calendar's `horizon_days`: ask for fewer days), `use_description` (true), `max_feed_bytes` (5 MiB); `max_pages` (`legistar` 5 pages of 500 meetings, `civicclerk` 20 pages of 15) |
| `communico`, `localist` | `base_url`, `days_ahead` (60), `use_description` (true), `max_feed_bytes` (5 MiB); `address` (`communico`: the library's address, the feed has none), `max_pages` (`localist`: 20 pages of 100) |
| `bibliocommons` | `client`, `days_ahead` (30), `max_pages` (20 pages of 50), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `nps_events` | `park_codes`, `api_key_file` or `api_key_env`, `days_ahead` (30), `max_pages` (20 pages of 50), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `revize_calendar` | `base_url`, `webspace`, `cms_host` (`cms6.revize.com`), `website` (link for events without their own page), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `libcal` | `base_url`, `calendar_id` (all), `days_ahead` (60), `max_pages` (20 pages of 48) |
| `assabet` | `client`, `days_ahead` (60) |
| `recdesk` | `client`, `event_types` (`['P']`), `days_ahead` (60) |
| `apptegy` | `organization` (a number), `website` (link of the entries), `days_ahead` (120), `times_are_local` (false: the offset the site sends counts; true takes the clock time in the calendar's zone), `max_pages` (20 pages of 20) |
| `mlb_schedule`, `nhl_schedule` | `team`, `show_scores` (false: true adds the result to the title of a finished game; for games of the last days set the calendar's `past_days`), `days_ahead` (`mlb_schedule`), `max_feed_bytes` (5 MiB) |
| `jsonld_page` | `page_url`, `page_max_age_hours` (3), `max_events_per_page` (200), `max_page_bytes`, `use_offers`, `use_description` (as for `jsonld_sitemap`) |
| `rss_feed` | `feed_url`, `date_from`, `day_first` (false: 5/6/2027 is May 6), `times_are_local` (false: true ignores a wrong time zone in the feed), `site_url`, `use_description` (true), `max_feed_bytes` (5 MiB) |
| `json_feed` | `url`, `items`, `[calendar.source.fields]`, `days_ahead`, `day_first`, `times_are_local`, `site_url`, `use_description`, `max_feed_bytes` (as above) |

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
  `mirror_delete_held` says why), also when a source stopped at `max_pages` or
  `max_events_per_page`, because an event behind the limit is not gone;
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
