# Changelog

All notable changes to this project are written down here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The version is written in `towncal.py` (`VERSION`,
`towncal --version`) and in `pyproject.toml`.

## [0.8.0] - 2026-12-31

**The first run after this update** writes the coming games of an `nhl_schedule` source again, because they get a new
end time. A calendar with more than `max_changes_per_run` (60) of them writes nothing and warns `too_many_changes`.
Look at `towncal run --dry-run`, then run `towncal run --force` once. To keep the old length set
`default_duration_minutes = 60`.

### Added

- `towncal run` ends with the result of each calendar in plain words on stdout: what changed, where the calendar is,
  what could not be read and why, and how to try again. The `level=...` lines on stderr keep their form.
- `towncal setup` asks for a name, a time zone, websites and a place (a calendar file or a CalDAV server) and writes a
  config that runs as it is. It uses what `discover` finds, explains a site that cannot be used, and never changes an
  existing file.
- A config key that towncal does not know, or that stands in the wrong table or at a source type that does not have
  it, is named in a warning (`config_unknown_key`) with the key that was probably meant. It was ignored without a word
  before, so a filter with a typing error let everything in. The run goes on as before.

### Documentation

- The README starts with a quick start: from nothing to a calendar file with real games in five minutes, without a
  calendar server.
- A guide for phones, `docs/phone.md`: import or subscribe, how to serve the file, privacy, the steps for iPhone and
  Android, and how long a change takes. With a picture of a finished calendar.
- FreeBSD needs `syslog_facility = "daemon"`: with the default `user` the lines of good runs were in no log file.

### Fixed

- The `summary` line said `level=ok` although sources had failed. It is now `level=warn` when no source could be read,
  and `level=info` when some failed or wait after a failure. The exit codes are the same. **If you watch for
  `level=warn`**, a calendar whose only source fails is now reported at the first failure.
- A key, token or password in the address of a feed was written to the log with the address. It is now `...`.
- `nhl_schedule`: a game took one hour in the calendar. The league gives no end time, so it now takes 2 hours 30
  minutes. `default_duration_minutes` of the calendar still wins, and all other source types keep their 60 minutes.

## [0.7.0] - 2026-12-27

**The first run after this update** may write many entries at once in three cases: with a `caldav_url` that has a
path (all changes, and with `mirror_delete` all deletes, that never reached the calendar), with `only_venue`
(entries of events that moved away from that place), and with `civicplus_calendar` (texts that come back, see
below). A calendar with more than `max_changes_per_run` of them writes nothing and warns `too_many_changes`. Look at
`towncal run --dry-run`, then run `towncal run --force` once.

### Added

- Filters for a calendar or a source: `only_times` (the weekend, after work), `only_age` and `exclude_age`,
  `only_free`, and `exclude_paid`. `json_feed` can read a field `ages`.
- Source types `oparl` (councils in Germany), `boardbook` (school boards), `myrec` (town recreation), and `mobilize`
  (volunteer and civic events). `towncal discover` finds the first three.
- Tested with Nextcloud, Baïkal, and Xandikos (README, "CalDAV servers"). `tests/test_own_server.py` tries a CalDAV
  server of your own.
- A server that wants a Digest login (Baïkal's default) is named as the reason of the refusal.

### Fixed

- A `caldav_url` with a path, such as Nextcloud's `/remote.php/dav`: the first run worked, but no later change
  reached an entry (warning `foreign_href`, "not ours to write").
- Items that a server names by their whole URL (Xandikos) are found.
- `towncal provision` on Xandikos said that the new calendar "exists but is not a calendar collection".
- `mirror_delete` with `only_venue`: an event of a `civicplus_calendar` was deleted when its page, which names the
  place, could not be read or was gone.
- An event that has an entry and moves to a place that `only_venue` does not take is kept current. Its entry showed
  the old place before. (In a mirror calendar it is deleted, as before.)

### Changed

- `civicplus_calendar`: the page of an event that is gone (404 or 410) while the event is still in the list was
  asked for in every run. It now waits like a page that fails, 1, 2, 4 ... hours, and is logged once a week. The text
  and the place of its last good copy stay in the entry while the cache has that copy (`cache_max_age_days`). The
  event pages of a sitemap are still looked at in every run.
- `robots.txt disallows` says so when the rules come from an old copy, because the robots.txt of the site cannot be
  read at the moment (`robots_unavailable_ok`).

## [0.6.0] - 2026-12-27

**The first run after this update** may rewrite many entries once: those of `escribe` (ends) and of feeds
with an older character set (letters). A calendar with more than `max_changes_per_run` of them writes nothing
and warns `too_many_changes`; look at `towncal run --dry-run`, then run `towncal run --force` once.
A sitemap source of which over 30% of the pages have long been gone (404) holds the deletes of `mirror_delete`
once for 3 days (`source_suspicious`), because those pages no longer count.

### Added

- A calendar can be an `.ics` file on this computer (`file`) in place of a collection on a CalDAV
  server, with the same filters, merging, cancellations and safety rules. The file is replaced in one
  step and only when its content changes; a file that towncal did not write is left alone.
- `times_are_local` for `ics_feed` (off by default): for sites that label their local times as UTC.
- `towncal discover` finds lists of events deeper inside a JSON answer, such as one list for each part
  of a country, and prints a block for each; it also reads GeoJSON (`properties`).
- `towncal discover` finds the iCalendar feeds of OpenAgenda (towns and culture in France and beyond)
  and of Engage by Campus Labs (student events); both are read with `ics_feed`.

### Fixed

- A source that suddenly returns far fewer items held the deletes of `mirror_delete` for one run only.
  It now holds them until the drop has lasted 3 days of good reads, or until `run --force`, also when the
  state file is lost in the meantime.
- Many event pages of a sitemap that answer 404 or 410 at once (3 or more, over 30%) are held and reported
  like such a drop; their events were deleted in the same run.
- The temporary state file is made new, never written through a link left in the state folder.
- An item in the collection with an impossible date no longer ends the whole run.
- `mirror_delete`: one page of a site that could not be read (an error, a timeout, a request to wait, a
  maintenance page) took the events of that page away. A page that cannot be read now holds the deletes
  of that run; the last good copy of an event page is used in the meantime. Deletes also wait when a
  write of the same run failed (a warning in every 4th such run in a row), and when the state file is new and
  so the usual size of a source is not known.
- An answer that ends too early is an error: a body shorter than its Content-Length, an iCalendar file that
  ends inside an entry. Half a feed looked like one with fewer events, and stayed in the cache. A feed that
  only lacks its last line `END:VCALENDAR` is read as before, but nothing is deleted from a mirror calendar. When it
  came twice just the same it is asked for with its ETag again, and in full once a week.
- A page over `max_page_bytes` does not replace the last good copy, and is not asked for more often because
  of that.
- An answer over 16 MiB, or one that takes more than 5 minutes, is given up and not asked for again in that
  run. One over 16 MiB is not asked for more often than any other page, and with its ETag when it has one.
- An HTML page that ends before its `</html>`, from a server that names no length, is asked for a second time;
  when the page had that tag in the last 7 days it is a failure, and from then on it is asked for no more often
  than a good page. A list that was cut off looked like one with fewer events.
- One event page of many (`jsonld_sitemap`, `civicplus_calendar`) that fails for good was asked for three times in
  every run, because its source counts as read and so never waits. It now waits like a source, 1, 2, 4 ... 24 hours,
  with one try each time, and `page_unavailable` comes once a week for it. A page that is gone (404, 410) is still
  looked at in every run. `run --force` asks for the pages that wait too, one try each.
- `civicplus_calendar`: a maintenance page with status 200 in place of an event's page no longer takes the
  text and the place out of the entry.
- An answer that a site packs (gzip, deflate) although towncal asks for plain text is unpacked, also a
  robots.txt and a sitemap that is a `.gz` file. It was read as noise. **The rules of a packed robots.txt count
  now**, so a source that was read by mistake can stop with `robots.txt disallows`. One packed in a way that
  towncal cannot read (br, zstd, also when no header says so) stops the source too, because its rules are not known.
- `robots_unavailable_ok` works for every source type, not only `ics_feed`, and also for a robots.txt that is
  no readable text or far too long. The rules of the last robots.txt that could be read count then, if there is one.
- A computer whose clock was wrong for a while: waiting times, cache copies and held drops dated in the
  future no longer count.
- A damaged state file no longer ends every run: what can be read of it is used, and one `state_damaged`
  line says so; the damaged file is kept as `state.json.damaged`. A damaged file in the cache counts as not
  there.
- `run --offline` works for sites without a robots.txt, and no longer counts a page that is not in the
  cache as a failure of the source, which put off its next real read.
- The state file is read under the lock, so a run that starts while another ends does not undo its notes.
- When the CalDAV server stops answering in the middle of a run, towncal stops after three writes in a
  row and does the rest in the next run; it waited for the timeout of each entry.
- An older character set named only in the Content-Type header is used (iCalendar and JSON feeds), unless
  most of the text is good UTF-8.
- An event over 31 days is left out as before, but no longer counted as unreadable: a museum with a few
  long exhibitions counted as a broken source. An event that is in the calendar and then becomes longer
  than that keeps its entries, also with `mirror_delete`; one long date of a series no longer takes the
  other dates with it.
- `escribe`: a meeting is marked as cancelled when the town only added a "Notice of Meeting
  Cancellation" to its documents; the end 23:55, which the system fills in, no longer blocks the evening.
- `max_feed_bytes` works for `iqm2` and `assabet` as the README says; `iqm2` looked at `max_page_bytes`, which no
  longer counts there.
- An answer that turned out to be of no use (a maintenance page, half a feed) is asked for in full the next time. Its ETag
  was sent before, and a site that then said "not modified" kept the source broken.
- The password is the first line of `password_file`; further lines were sent as part of it.

### Changed

- Errors of a first run say what to correct: a wrong login, a user without rights, a server that cannot
  be reached or is no CalDAV server, a missing password file, an unknown time zone.
- A config that is not valid gives one `config_invalid` line in place of `crashed` (exit code 3 as
  before). A `--calendar` name that is not in the config is an error; it did nothing and exited with 0.
- A missing password no longer stops the calendars that are written to a file.
- A calendar without any source says so (`no_sources`).
- `towncal discover` asks no address twice.
- README: the first calendar step by step, a cron line that works, systemd units, and how to notice a
  site with a wrong time zone.

## [0.5.0] - 2026-12-25

### Added

- Source type `nps_events`: the programs, tours and walks of the US national parks, read with the
  user's own free API key. The key comes from a private file (`api_key_file`) or an environment
  variable (`api_key_env`); a key in the config itself is refused, and a key written by mistake as
  the name of the file or variable is not shown in the error.
- `robots_disallow_ok` for `ics_feed`, off by default: reads the calendar address you wrote although
  robots.txt refuses it, for example a public Google calendar. The pause between requests stays, and
  every run logs that the setting is used.
- `towncal discover` finds the calendar feed of Municode Meetings (public meetings) and of WordPress
  sites with the Events Manager plugin; both are read with `ics_feed`, the README says how.

### Changed

- `librarycalendar_json`: the README and `towncal discover` say that LibraryCalendar's robots.txt
  refuses programs by default. Since 0.4.0 towncal reads robots.txt as RFC 9309 says and so obeys it.
- The secret address of a private Google calendar (`.../private-<letters>/basic.ics`) no longer
  appears in log lines, in the saved state's error text or as the link of an entry.

## [0.4.0] - 2026-12-25

### Added

- Source types for public meetings (council, committees, boards): `legistar`, `civicclerk`,
  `escribe` and `iqm2`. They are meant for a calendar of their own (README "Supported sources").
- Source types for libraries, universities and towns: `communico`, `bibliocommons`, `localist`,
  `revize_calendar` and `recdesk` (town recreation programs).
- Source types `libcal` (Springshare LibCal, public and university libraries) and `assabet` (Assabet
  Interactive, public libraries in New England).
- Source type `apptegy` for the events of schools and school districts. The offset the site sends
  counts, so a school in another time zone than the calendar's is converted (`times_are_local`
  takes the clock time instead).
- Source types for one team's games: `mlb_schedule` and `nhl_schedule`.
- General source types: `json_feed` (any JSON list, the config names the fields: open-data portals),
  `rss_feed` (RSS and Atom feeds of events) and `jsonld_page` (one page with the schema.org data of
  its events).
  In `rss_feed` and `json_feed` a readable date keeps its AM or PM ("Jan 5, 2027 7:00 PM" is 19:00),
  and seconds or milliseconds since 1970 (10 or 13 digits) may also be written as text.
  A feed in an older character set (ISO-8859-1, windows-1252 and the like) or in UTF-16 is read as
  what it is, also when the feed is UTF-8 and only its first line says otherwise.
- `towncal discover URL` looks at a website, tries the source types that fit and prints the config
  blocks to paste.
- Repeating events: BYSETPOS in monthly and yearly rules ("the last weekday of the month").
- Filters `only_title`, `only_category` and `only_venue`, for a calendar or a source: take only the
  events that match, for example one branch of a library.

### Changed

- The config is checked more closely before a run: every source type names the keys it needs, a
  filter that is a plain text instead of a list is refused (it was read letter by letter), and a
  bad regex is reported with its key.

- README: the introduction also names sports schedules as a use (rec league and professional
  team `ics_feed` feeds).
- The one-line description (`pyproject.toml`, `towncal --help`) names sports schedules too:
  "Local events and sports schedules in your own CalDAV calendar".

### Fixed

- `FREQ=DAILY` with `BYDAY` repeats only on those weekdays (it repeated every day), and a monthly
  rule with `BYDAY` and `BYMONTHDAY` ("Friday the 13th") only on days that are both.
- `mirror_delete` deletes nothing in a run in which a source stopped at `max_pages` or
  `max_events_per_page`: an event behind the limit is not gone.
- `rss_feed`: items that share one link or id are no longer dropped as duplicates; title and start
  tell them apart.
- A repeating event whose `UNTIL` carries a time ends at that moment. The last day was read from the
  digits alone, so a series that ends "until 04:59 UTC" got one entry too many in American zones.
- `python3 towncal.py ...` (running the file itself, as the README shows) crashed with a
  `NameError` in every command that reads the config; the installed `towncal` command was not
  affected. A test now runs the file as a script.
- robots.txt is read as RFC 9309 says. Python's own parser takes the first rule that matches in
  file order, does not know the wildcards `*` and `$`, and loses the first group after a
  byte-order mark, so towncal fetched some addresses that sites forbid (for example
  `Disallow: /*?format=json`) and skipped some that they allow. A source that worked only
  because of this now reports "robots.txt disallows ...".
- A `Crawl-delay` longer than the rest of the run ends that source with "run deadline reached"
  instead of sleeping past `run_deadline_minutes`.
- A page or description with very many `<` or `<script` without an end no longer stalls the run
  (the time grew with the square of the length: over 10 seconds for 120 kB).
- HTML tags that a source sends escaped (`&lt;script&gt;`) no longer end up as tags in titles,
  places and descriptions.
- A sitemap or feed that declares XML entities of its own is refused, wherever the declaration
  stands.
- JSON nested deeper than the parser goes is reported as an answer that is not JSON, not as a bug.
- `localist`: one day of an event that cannot be read no longer drops the event's other days.
- `discover` no longer ends with a traceback on a broken feed or on JSON keys with control
  characters.

## [0.3.0] - 2026-12-20

### Added

- `mirror_delete = true` (calendar, default off): opt-in special case for a calendar that must
  mirror its sources exactly. An entry towncal made that no source lists any more is deleted
  (conditional DELETE), only in a run in which every source was read fine (none failed, skipped,
  disabled, empty, with parse errors or a suspicious drop; not `--offline`), within
  `max_changes_per_run`, never another client's item or frozen history. `--dry-run` lists the
  deletes, each delete is logged, and every run warns on stderr and in an info line.
- `past_days = N` (calendar): the last N days are kept current as well (scores added to a
  game's title after it was played); older entries stay frozen.
- `adopt_any_file_name = true` (calendar, with `adopt_feed_uids`): take over an older
  importer's item in place also when its file name is not `<UID>.ics`.
- Config check: these keys must be booleans / a whole number 0..3660.

### Changed

- A takeover run (no entries of towncal's yet, items adopted from an older importer) counts as
  the first import: its limit is `max_initial_import`.

## [0.2.0] - 2026-12-20

### Added

- Source type `ics_feed`: plain iCalendar (`.ics`) subscription feeds, fetched like every other
  source (robots.txt, cache, conditional GET, size limit `max_feed_bytes`, public addresses only).
  Start and end with time zones, UTC, floating and all-day dates; title, place, link,
  description and `STATUS:CANCELLED`. Repeating events are expanded inside the horizon
  (DAILY, WEEKLY, MONTHLY, YEARLY with INTERVAL, COUNT, UNTIL, BYDAY, BYMONTHDAY, BYMONTH;
  EXDATE, RDATE, RECURRENCE-ID); any other rule is a parse error, never a guess.
- `keep_uids` (source) and `adopt_feed_uids` (calendar): take over a calendar that a simple
  importer filled with the feed's UIDs, in place and without duplicates; `keep_alarms` copies up
  to three relative display alarms.
- `robots_unavailable_ok` (source): a robots.txt that answers 5xx or not at all counts as no
  rules for that source; it is asked once and does not block the host.

## [0.1.0] - 2026-12-20

First public release. Since the first review copy (outside review, 2026-12-20) it also has the
fixes listed under "Fixed" and "Security".

### Added

- Commands `run`, `provision` and `status`, options `--dry-run`, `--offline`, `--force`,
  `--calendar` and `--config`; console script `towncal` (`pip install .`).
- Four source types: `civicplus_calendar` (CivicPlus calendar list pages and detail pages),
  `jsonld_sitemap` (schema.org Event JSON-LD on pages listed in a sitemap), `tribe_events` (The
  Events Calendar REST API) and `librarycalendar_json` (LibraryMarket LibraryCalendar JSON feed).
- Polite fetching: robots.txt and Crawl-delay, a minimum delay between requests to one site,
  conditional GET with a local cache, Retry-After back-off, retries on network errors, a
  back-off of 1 to 24 hours for a failing source, a configurable User-Agent
  (default `towncal/<version>`).
- Filters on title and category, per calendar and per source; merging of the same event from
  several sources by priority; rain dates attached to their event; one entry per day for
  multi-day events with each day's hours.
- Safety rules: never DELETE; writes only to its own items (`<collection>/<32 hex>.ics` carrying
  `X-EVENT-SYNC-KEYS`); past events frozen; a failed or empty source changes nothing; change-count
  limits (`max_changes_per_run`, `max_initial_import`, override `--force`); If-Match /
  If-None-Match on every write.
- Several calendars (towns) in one config, each with its own collection, filters, sources and
  state; `match_ignore_words` for words like the town's name that should not make two events
  look alike.
- VTIMEZONE built from the system time zone database for any IANA zone.
- Standard library logging to stderr, optionally also to the local syslog (`syslog = true`);
  one-run-at-a-time lock (`fcntl`) in the state directory; the CalDAV password from a 0600 file or
  an environment variable, never logged.
- Tests with fake sources and an in-memory CalDAV server; an optional integration test against a
  real Radicale.

### Fixed

- JSON-LD events are identified by their own `url` or `@id`, else by the full page URL, not by
  the last path part: `/2026/christmas-fair` and `/2027/christmas-fair` are two events, and next
  year's edition is imported although last year's entry is frozen. Keys in the older form (last
  path part) are replaced in place on the next run (same entry, no duplicate, nothing deleted).
- A JSON-LD date without a time (`"startDate": "2026-12-19"`) is an all-day entry
  (`DTSTART;VALUE=DATE`), not 00:00-01:00.
- Every Event on a JSON-LD page is read, not only the first; `@graph` lists and Event subtypes
  (`MusicEvent`, `Festival`, ...) are recognised; an event repeated on a page counts once.
- Merging: two same-title events at places that share no significant word stay two entries; the
  match against entries already in the calendar checks the start time (3 hours) and the place
  too; every merge is logged with its similarity score.
- While a source is down, a cancellation or postponement from a working source of higher priority
  still reaches the entry (status only; the down source's details are kept).
- `towncal run --dry-run` works before `towncal provision`: a missing collection is planned as
  empty (a real run still stops with `collection_missing`).
- Several JSON-LD events on one page without their own `url` or `@id` get one key each (page URL
  + `~` + name, plus the start date when a name repeats); before, they overwrote each other on
  every run. A page with one such event keeps its key. A UID collision derives a really different
  UID (day and title) or is skipped with a warning.
- A dead page in a sitemap is skipped (`page_unavailable`); the source fails only when no page
  could be read.
- An end before the start is dropped (end not announced); a timed start with a date-only end ends
  that day; an event over 31 days is a parse error; dates that overflow are caught.
- `run --dry-run` over the change limit prints the plan before the `too_many_changes` warning.
- An entry at a foreign href is skipped with warning `foreign_href` instead of ending the run.
- The Events Calendar: ids must be plain (`[A-Za-z0-9_-]`); unexpected shapes of categories and
  organizer are tolerated.
- `http.client.HTTPException` (IncompleteRead, BadStatusLine) is caught in both transports.
- robots.txt: any 4xx except 429 means no rules (RFC 9309).
- HTTP cache files not refreshed for `cache_max_age_days` (30) are removed after each run.
- "Ages 3 - 5 pm", "June 3 - 5 pm", "Grades 6 to 8 p.m." are not read as time ranges.
- A CivicPlus multi-day timed event that started in the past but is still running is kept.

### Security

- Only `http` and `https` URLs, in the config and when fetching (no `file:`, `ftp:`, `data:`).
- Hosts that resolve to loopback, private, link-local or other non-public addresses are refused,
  also as redirect targets, unless listed in `allow_private_hosts`.
- Sitemap pages only on the sitemap's host (`allowed_hosts` for more); The Events Calendar paging
  only on its own site; caps `max_pages` (300), `max_events_per_page` (50) and `max_events` (2000
  per source).
- `URL` properties are written only for valid absolute http(s) URLs (no line-break injection).
- The address actually connected to is checked (DNS rebinding); NAT64 addresses are judged by
  their IPv4 part.
- Linear-time HTML parsing (JSON-LD script blocks, CivicPlus list and detail pages),
  `max_page_bytes` (2 MiB) per HTML page and `run_deadline_minutes` (45) per run.
- Control and line-separator characters in source text become spaces in iCalendar values and
  escapes in log lines; stored entries are split on CR LF only.
- `caldav_url` must be http(s); plain http only to a loopback host unless `allow_insecure_caldav`.
