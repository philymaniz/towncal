# Supported sources

The websites and feeds that [towncal](../README.md) can read. The keys of each `type` are in the
[configuration](configuration.md#calendarsource).

Many town halls, libraries and chambers of commerce use one of these platforms, and many teams, clubs
and schools publish a plain iCalendar feed. To find out which, let towncal look:

```
towncal discover https://www.example.gov/          # --timezone ZONE if the site is not in your time zone
```

Without `--timezone` it takes the time zone of your computer, like `towncal setup`, and says which one that is (UTC
when the computer does not name one). It reads the page (from a home page also up to three of its calendar pages),
tries the types that fit with one short read each, and prints a `[[calendar.source]]` block for each one that works,
with the number of events and a few titles. It needs no config and changes nothing. Compare the titles with the site
before you paste a block. It obeys robots.txt and the pause that a site asks for, so it can take a few minutes. It does
not know `mlb_schedule`, `nhl_schedule` and `nps_events`, and it cannot see what a page builds with scripts only. When
it finds nothing, open the site's events page and look at the URL and the page source:

| `type` | Platform | How to recognise it and what to put in the config |
|---|---|---|
| `civicplus_calendar` | CivicPlus municipal websites | The calendar is at `https://<town site>/Calendar.aspx`; the filter list shows the calendars (each has a `CID` number, visible in the URL when you pick one, e.g. `Calendar.aspx?CID=25`). Set `base_url` to the site's root and list the wanted calendars under `[calendar.source.categories]` as `CID = "name"`. towncal reads the month list views (`Calendar.aspx?CID=..&view=list&month=..&year=..`) and, with `detail_pages = true`, each event's detail page for the place, address and description. Leave out the meeting and holiday calendars. |
| `jsonld_sitemap` | Any site whose event pages carry schema.org `Event` data (Wix event pages, many WordPress and Squarespace sites) | View the source of one event page and look for `<script type="application/ld+json">` with `"@type": "Event"`. Then find the sitemap that lists the event pages: start at `https://<site>/sitemap.xml` (often an index; on Wix it is `event-pages-sitemap.xml`). Set `sitemap_url` to it. Pages are refetched only when the sitemap's `lastmod` changes or after `page_max_age_hours`. |
| `tribe_events` | WordPress with The Events Calendar (StellarWP) | `https://<site>/wp-json/tribe/events/v1/events` returns JSON. Set `base_url` to the site's root. Some sites label local times as UTC; keep `times_are_local = true` unless the times come out wrong. |
| `ics_feed` | Any plain iCalendar (`.ics`) subscription feed: sports schedules, school calendars, club calendars | The "subscribe" or "add to calendar" link of the site (`webcal://` becomes `https://`). Set `feed_url`. For one team out of a calendar with many, see ["One team out of a shared calendar"](#one-team-out-of-a-shared-calendar). Each VEVENT becomes an entry: start and end (time zones, UTC, all-day dates; an all-day event over several days becomes one entry per day), title, place, link, description and `STATUS:CANCELLED`. Repeating events (RRULE) are expanded inside the horizon; see below. |
| `librarycalendar_json` | LibraryMarket LibraryCalendar (many public libraries) | **Refused by the platform by default:** its robots.txt (seen December 2026, the same file at each of the few sites looked at) lets in named search engines and link previews only, and towncal obeys it, so expect this type to fail with "robots.txt disallows". It works only for a library whose robots.txt permits it. Event pages look like `https://<name>.librarycalendar.com/event/<id>` (or the library's own domain). The JSON feed is `/events/feed/json` on the same host. Set `feed_url`, and `include_program_types` to the program types you want (the names shown in the site's filter). |
| `communico` | Communico (public libraries) | The events page is at `https://<name>.libnet.info/events`. Set `base_url` to `https://<name>.libnet.info`. For one branch only: `only_venue = ['(?i)^north branch']`. |
| `bibliocommons` | BiblioCommons (public libraries) | The events page is at `https://<client>.bibliocommons.com/events`. Set `client`. A big library has hundreds of events a week: use `only_venue` for your branch and a small `days_ahead`. Some libraries refuse programs; leave those alone. |
| `localist` | Localist (universities, city guides) | `https://<site>/api/2/events` returns JSON. Set `base_url` to the site's root. An event over several days becomes one entry per day. |
| `nps_events` | US National Park Service: the programs, tours and walks of any national park | Needs your own free API key, see "National parks" below. Set `park_codes` to the four letters in the park's address: `https://www.nps.gov/acad/` is `['acad']`. |
| `revize_calendar` | Revize municipal websites | The page source names `revize.com` and has a line `RZ.webspace = "<name>"`. Set `base_url` to the site's root and `webspace` to that name. The whole calendar, with its past, comes as one file (some megabytes on an old site). |
| `libcal` | LibCal by Springshare (public and university libraries) | The calendar is at `https://<name>.libcal.com/`. Set `base_url` to that address. All public calendars of the library are read; for one of them set `calendar_id` to its number (the `cal[]=` or `cid=` number in the links of the calendar page). For one branch: `only_venue = ['(?i)^central']`. The staff contact and the number of free seats are not copied. |
| `assabet` | Assabet Interactive (public libraries, mostly New England) | The calendar is at `https://<client>.assabetinteractive.com/calendar/`. Set `client`. One page is read per month. |
| `recdesk` | RecDesk (town recreation departments) | The calendar is at `https://<client>.recdesk.com/Community/Calendar`. Set `client`. Taken are the programs (classes, trips, camps). Bookings of halls and fields can carry the names of private people and are left out; the log line `recdesk_skipped` shows their letters, and `event_types = ['P', 'X']` would add type `X`. Private items and items of a member are never taken. |
| `myrec` | MyRec (town recreation departments) | The calendar is at `https://<client>.myrec.com/info/calendar/default.aspx`. Set `client`. Taken are the programs, one entry for each date. The calendar does not name the place. Bookings of halls and fields can carry the names of private people and are never taken |
| `mobilize` | Mobilize (volunteer and civic events, many of them political), one organization | Set `organization` to its number: it is the `id` of `sponsor` in the answer of `https://api.mobilize.us/v1/events`, or ask the organization. Of an event with a private address only the town is taken, and never the contact person |
| `apptegy` | Apptegy (websites of schools and school districts) | The page source of the school's events page names `thrillshare.com/api/v4/o/<number>/cms/events`; `towncal discover` finds the number. Set `organization` to it and `website` to the events page (the events have no pages of their own). |
| `mlb_schedule` | Major League Baseball, one team | Set `team` to the team's number: open `https://statsapi.mlb.com/api/v1/teams?sportId=1` in a browser and look for its `id` (Boston is 111). The service is for personal, non-commercial use. Home games only: `only_venue = ['^Fenway Park$']`. |
| `nhl_schedule` | National Hockey League, one team | Set `team` to the team's three letters as in its scores ("BOS"). The league gives no end time, so a game is entered as 2 hours 30 minutes, about what one takes without overtime (another length: `default_duration_minutes`). |
| `jsonld_page` | Any events page that carries the schema.org `Event` data of all its events | As for `jsonld_sitemap`, but the data is in the source of the list page itself. Set `page_url`. Only that one page is read. |
| `rss_feed` | RSS and Atom feeds whose items are events | Set `feed_url`. See "Feeds and open data" below for where the day of the event comes from. |
| `json_feed` | Any address that answers with a JSON list of events, for example open-data portals (Socrata, ArcGIS) | Set `feed_url` and name the fields. See "Feeds and open data" below. |

Please respect each site's terms and robots.txt, keep the default request pacing (`min_delay`,
the cache and the default run frequency of a few times a day), and stop if a site asks you to.

## Public meetings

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
| `boardbook` | BoardBook Premier (school boards in the United States) | The meetings are at `https://meetings.boardbook.org/Public/Organization/<number>`. Set `organization` to the number. A board puts a meeting there with its agenda, often only a week before |
| `oparl` | OParl, the open standard of council information systems in Germany | Find the town's address in the [list of OParl servers](https://dev.oparl.org/api/endpoints) and set `system_url` to it. A server for several towns needs `body`, the name of one (the error names them). Asked for are the meetings changed in the last 12 months (`changed_months`): some servers are slow or give 10 meetings a page, so the first run can take minutes. A smaller number makes it shorter. Since an older meeting may still be on, nothing is deleted from a mirror calendar with such a source |
| `ics_feed` | Municode Meetings (CivicPlus) | The meeting calendar is at `https://<client>.municodemeetings.com/calendar`. Set `feed_url = "https://<client>.municodemeetings.com/calendar/ical/%2A/calendar.ics"`. The feed has no end times, and its entries do not get the category "Public meeting". Some towns have only a table on that page and no feed. |

## Repeating events in `ics_feed`

A series is expanded in its own time zone inside today and
`horizon_days` (FREQ DAILY, WEEKLY, MONTHLY and YEARLY with INTERVAL, COUNT, UNTIL, BYDAY with
ordinals, BYMONTHDAY, BYMONTH, BYSETPOS for monthly and yearly rules; BYDAY with DAILY or with
BYMONTHDAY narrows the days; EXDATE, RDATE and changed or cancelled single instances via
RECURRENCE-ID), at most 500 instances per series. Each instance is its own entry with the key
`<source id>:<UID>/<YYYYMMDD>`, so merging, cancellations and the frozen past work as for every
other source. A rule with other parts (BYHOUR, BYWEEKNO, HOURLY and so on) is not guessed: that
event is counted as a parse error and logged.

## Feeds and open data

`rss_feed`: the publishing date of a feed item is normally not the day of
the event, so towncal looks for a field with the event's own date (`startdate`, `dtstart`,
CivicPlus' `EventDates` and similar). When a feed has none, the run says so and you set
`date_from`: `"title"` ("Dec 24, 2026: Concert"), `"description"` (Trumba: the text starts with the
date), `"published"` (Localist: the publishing date is the event's) or the name of another field.
A date in a text needs its year; an item without one is counted as a parse error, never guessed.
"Ongoing through ..." items are left out.

`json_feed`: `feed_url` may contain `{today}` and `{horizon}` (they become dates like `2027-01-31`; write
a blank as `%20`, `>` as `%3E` and `'` as `%27`), `items` is the path to the list (`"features"` for
ArcGIS, leave it out when the answer is the list), and `[calendar.source.fields]` names the fields.
Paths are split at dots, so a key with a dot in its name cannot be named:

```toml
[[calendar.source]]
id = "city-permits"
name = "City events (open data)"
type = "json_feed"
feed_url = "https://data.example.gov/resource/abcd-1234.json?$limit=1000&$where=start_date%3E%27{today}%27"
[calendar.source.fields]
id = "event_id"                     # leave it out when there is none: title and start are the key
title = "event_name"
start = ["event_date", "start_time"] # one field, or a day and a clock time
end = ["event_date", "end_time"]
venue = "location.name"             # a path with dots; "places.0.name" = the first of a list
```

The other fields are `all_day`, `address`, `description`, `category`, `url`, `status`, `cancelled`,
`cost`, `organizer`, `ages` and `registration_url`. Dates may be ISO text, seconds or milliseconds since
1970, or readable text with a year. A start at midnight without an end, or with an end at midnight
or 23:59, is an all-day entry. Do not map fields with a person's name, phone number or mail address.
If the log says `duplicate_ids`, the id is not unique per day: write `id = ["event_id", "event_date"]`.

## National parks

`nps_events` reads the events of the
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

## One team out of a shared calendar

A league, a rink, or a school often publishes one calendar with the games of every team. Your calendar program can
subscribe to it, but then it shows all of them. towncal reads the same feed, takes only the games of your team, and
keeps them up to date in a calendar that holds nothing else. A calendar of its own for the team is usually best: you can
switch it on and off, give it a color, and share it with your teammates.

**It fits** when the calendar has an iCalendar address for subscribing, and when the titles name the teams, as in
`River Otters Vs Mud Newts`.

**It does not fit** when the titles say only "League game" or "Home team Vs away team", because then nothing tells your
team's games from the others. It is not needed when the league gives each team a feed of its own. Take that feed without
a filter.

This example takes the games of the River Otters from the calendars of two divisions. All names are made up:

```toml
[[calendar]]
name = "river-otters"
display_name = "River Otters"
timezone = "America/New_York"
file = "~/river-otters.ics"                  # or collection = "/you/river-otters/" on a CalDAV server
default_duration_minutes = 90
match_ignore_words = ["river", "otters", "vs"]

[[calendar.source]]
id = "north"
name = "Exampleton League, North Division"
type = "ics_feed"
feed_url = "https://calendar.example.org/north.ics"
only_title = ['(?i)\briver\s+otters\b']
venue = "Example Ice Rink"
address = "1 Rink Road, Exampleton"

[[calendar.source]]
id = "south"
name = "Exampleton League, South Division"
type = "ics_feed"
feed_url = "https://calendar.example.org/south.ics"
only_title = ['(?i)\briver\s+otters\b']
venue = "Example Ice Rink"
address = "1 Rink Road, Exampleton"
```

| Key | What it does here |
|---|---|
| `name`, `display_name` | The short name that towncal knows the calendar by, which never changes, and the name that you see |
| `timezone` | Your time zone. Such feeds often give the times in UTC, and towncal turns them into yours |
| `file` or `collection` | Where the calendar is written |
| `default_duration_minutes` | The length of a game for which the feed gives no end. An end in the feed always wins |
| `match_ignore_words` | The words of your team's name, in small letters, and `vs`. Needed with two or more sources: two games on one evening that differ only in the opponent look alike, and without this towncal can take them for one game. With it only the opponents are compared |
| `id`, `name` of a source | The short name of the source, which never changes, and the name that the entries show |
| `type`, `feed_url` | An iCalendar feed, and its address |
| `only_title` | Only titles that match are taken. `(?i)` makes capital and small letters the same, `\b` is the edge of a word, and `\s+` is one or more blanks. Words around the name do no harm, such as "Playoffs 1 River Otters Vs 4 Mud Newts". If the league sometimes writes the name another way, add that as a second pattern: `['(?i)\briver\s+otters\b', '(?i)\briver\s+oters\b']` |
| `venue`, `address` | The place of a game for which the feed names none. Beside a place that another feed names for the same game it does not count: the named one is taken. Two places here without a word in common keep games of the same title and time apart, so give every source that can list the same game the same place, as above. Leave them out when the league plays in several places and does not say where |

Leave out the second source when your team plays in one calendar only. If the shared calendar is a public Google
calendar, read ["Google calendars"](#google-calendars) first: such an address needs one more key, and that is your
decision.

Do a dry run and compare the games with the league's page:

```
towncal run --dry-run --calendar river-otters
```

An empty list can be right, because many leagues enter their games only a week or two ahead. The line `source` of
`towncal run --dry-run --verbose` says how many events the feed has and how many were taken.

**What you see when something changes**

- **A game moves:** its entry moves, when the league changes the event. When the league deletes the event and enters a
  new one, the new game is added, and the old entry stays (see the point below on a game that is gone from the
  feed). If both are on the same day, within three hours, and against the same opponent, the old entry becomes the new
  one. That rule is a guess: two real games against one opponent on one evening can be taken for one moved game, or for
  one game that two sources list. No setting changes the three hours, and `match_ignore_words` only keeps games against
  different opponents apart. A new event that names another place than the feed named before is added as a game of its
  own, unless that place was exactly the one of `venue` and `address`.
- **A game is cancelled:** the entry stays and is marked as cancelled, when the feed says so or the title has the word
  "cancelled". A title without that word gets `CANCELLED: ` in front. With the word "postponed" in the title the entry
  is marked as postponed, which is "tentative" in a calendar.
- **A game is gone from the feed:** the entry stays, because towncal deletes nothing by itself. If the calendar should
  show exactly what the league lists, set `mirror_delete = true`, and read
  ["Mirror calendars"](configuration.md#mirror-calendars-mirror_delete) before you do.
- **A game was entered as a repeating event:** each date is an entry of its own, and the filter looks at the title of
  each date. See ["Repeating events in ics_feed"](#repeating-events-in-ics_feed).

## Google calendars

Many clubs and towns keep a public Google calendar. Its iCal address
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

## Tried addresses for the general types

(December 2026; each source needs its `id` and `name` too):

| What | Source |
|---|---|
| A Meetup group | `type = "ics_feed"`, `feed_url = "https://www.meetup.com/<group>/events/ical/"` |
| Eventbrite events of a city | `type = "jsonld_page"`, `page_url = "https://www.eventbrite.com/d/<state>--<city>/events/"` (the first page only) |
| Bank holidays in the United Kingdom | `type = "json_feed"`, `feed_url = "https://www.gov.uk/bank-holidays.json"`, `items = "england-and-wales.events"`, `fields = {title = "title", start = "date"}` |
| Rocket launches | `type = "json_feed"`, `feed_url = "https://ll.thespacedevs.com/2.3.0/launches/upcoming/?limit=20&mode=list"`, `items = "results"`, `fields = {id = "id", title = "name", start = "net"}` |
| An agenda on OpenAgenda (towns, theatres and festivals in France and beyond) | `type = "ics_feed"`, `feed_url = "https://openagenda.com/agendas/<number>/events.v2.ics"`; `towncal discover https://openagenda.com/<agenda>` finds the number. The licence of the data (often the French Open Licence) asks you to name the source if you publish the calendar: keep the source lines of the entries. |
| Student events of a campus on Engage (Campus Labs) | `type = "ics_feed"`, `feed_url = "https://<campus>.campuslabs.com/engage/events.ics"` (a campus can switch it off) |
| A college team | `type = "ics_feed"`, `feed_url = "https://<team site>/calendar.ashx/calendar.ics"` (sites by Sidearm Sports) |

## Calendars of WordPress sites

There are many calendar plugins. `towncal discover` recognises the
two that can be read well:

- *The Events Calendar*: `type = "tribe_events"`.
- *Events Manager*: `type = "ics_feed"`, `feed_url = "https://<site>/events.ics"`. The site gives at most
  its next 50 events (its owner can change that). Compare its times
  with the site: see "Times that are hours off".

The feed of *My Calendar* (`/feed/my-calendar-ics/`) holds only the current month and can show dates
that the site has taken out of a series, so it is not recommended. For another plugin look for an iCal
link on the calendar page, or try `towncal discover`.

## Times that are hours off

Some sites have their calendar software set to "UTC+0", or to another fixed
offset, instead of the town's time zone. Their feed then gives the wrong time, and so does the calendar.
Compare one event of a new source with the site's own page, best one in summer and one in winter. If they
differ, open the feed in a text editor and look for that event's `DTSTART`. The site says 7 pm and the feed
says `DTSTART:20270710T190000Z` (or `TZID=UTC`): the clock time is right and only its time zone is wrong.
Set `times_are_local = true` on the `ics_feed` source, and towncal takes every clock time of the feed as a
time in the calendar's `timezone`. If the clock time in the feed is not the one on the site, the setting does
not help: an entry that is an hour off for half of the year comes from a fixed offset such as "UTC-5", which
only the site's owner can correct. Do not set it for a feed that is right.

## Why not the iCal feeds?

CivicPlus and The Events Calendar also offer plain iCal exports, and
those are fine to subscribe to directly if they give you what you need. towncal reads the richer
sources because they carry what the feeds lose or garble: one entry per day with that day's hours
for multi-day events, the place and address from the detail page, the category for filtering,
the organizer's own page for its own events, cancellation and postponement marks, and rain dates.
It also needs one stable key per event to merge several sites into one entry and update it in
place. Some sites block their iCal export in robots.txt, and towncal respects that unless you decide
otherwise for a single address (`robots_disallow_ok`).
