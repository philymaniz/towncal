# Configuration

All settings of [towncal](../README.md), then mirror calendars, logging, and CalDAV servers. How to recognise the
`type` of a website is in ["Supported sources"](sources.md).

Default path: `$TOWNCAL_CONFIG`, else `$XDG_CONFIG_HOME/towncal/towncal.toml`, i.e.
`~/.config/towncal/towncal.toml`. Override with `--config FILE`. `towncal.example.toml` is a
commented example with the usual settings; the tables below have all of them.

A key that towncal does not know (a typing error), or one in the wrong table, changes nothing. `run`, `provision` and
`status` name it in a line `level=warn config_unknown_key key=only_titel table=[calendar.filters] ... did you mean
only_title?`, never with its value, and go on. In TOML a key belongs to the table header above it: a setting of
`[global]` below `[[calendar]]` is one of the calendar.

A key that had another name before still works under it, see "Older names". What you can rely on is in
"The promise of 1.0.0".

## `[global]`

| Key | Default | Meaning |
|---|---|---|
| `caldav_url` | (required for a `collection`) | Base URL of the CalDAV server, e.g. `http://127.0.0.1:5232` |
| `caldav_user` | (required for a `collection`) | CalDAV user name |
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
| `syslog_tag`, `syslog_facility` | `towncal`, `user` | Syslog identity and facility. On FreeBSD set `syslog_facility = "daemon"`, or the lines of good runs are in no file (see "Logging") |

## `[[calendar]]` (one per town)

| Key | Default | Meaning |
|---|---|---|
| `name` | (required) | Short name, `[a-z0-9-]`, used by `--calendar` and in the state. Do not change it later |
| `collection` | (this or `file`) | Collection path on the server, at least two segments, e.g. `/towncal/mytown-events/` |
| `file` | (this or `collection`) | A calendar file on this computer: a full path (`~` works) that ends in `.ics`. See ["A calendar in a file"](../README.md#a-calendar-in-a-file) |
| `display_name` | the `name` | Calendar name shown in clients and in the result of a run. Any text |
| `description`, `color` | empty, `#2E7D32FF` | Set by `provision` |
| `timezone` | (required) | IANA time zone of the town, e.g. `America/Chicago`, `Europe/Berlin` |
| `horizon_days` | 400 | How far ahead events are taken, in days. It counts for every source. Where a source has `days_ahead`, that one source is asked for fewer days, and never for more than `horizon_days` |
| `match_threshold` | 0.6 | Title similarity at which two sources' events on one day are one event |
| `match_ignore_words` | `[]` | Words left out of that comparison (the town's name, which is in every title) |
| `max_changes_per_run` | 60 | Write limit per run (see ["Safety rules"](how-it-works.md#safety-rules)) |
| `max_initial_import` | 200 | Write limit when the calendar holds no entries of towncal's yet (also a takeover run, see below) |
| `default_duration_minutes` | 60; NHL games 150 | Length of an event with a start time but no end. A number here counts for every source of the calendar, NHL games too; an end time that a source gives always wins |
| `rain_date_pattern` | `(?i)\s*[-:]?\s*\brain date\b.*$` | Title part that marks a rain date |
| `past_days` | 0 | The last N days are read and kept current too (a score added to a game's title after it was played); older entries stay frozen. 0..3660 |
| `mirror_delete` | false | **Special case, deletes.** See "Mirror calendars" |
| `adopt_feed_uids`, `adopt_any_file_name` | false | Taking over an older importer's items, see below |
| `enabled` | true | false: this calendar is left as it is, `run` and `provision` pass it by |

`[calendar.filters]`: lists of Python regexes. A source may have the same keys of its own. They stand directly in its
table `[[calendar.source]]`, not in a table `filters`.

| Key | Meaning |
|---|---|
| `exclude_title`, `exclude_category` | An event that matches one of them is left out |
| `only_title`, `only_category`, `only_venue` | Only events that match one of them are taken; `only_venue` looks at the place and the address (one branch of a library). With a list in the calendar and one in the source, an event must match both. An event without a category does not pass `only_category` |
| `only_times` | Only events that start at these times: `['sat-sun', 'mon-fri 17:00-24:00']` = the weekend, and after work. Days are `mon` to `sun`. The times are those of the calendar's `timezone`, the end is not included. Of an event over several days each day counts by itself. An event without a time is taken when its day is named |
| `only_age`, `exclude_age` | Regexes on whom the event is for, as the source says it ("Children, Families"). An event without that does not pass `only_age`. Every site has its own words (one library says "Young Reader"): run once without the filter and look at the line `Ages:` or `For:` of the entries. Read from `librarycalendar_json`, `communico`, `bibliocommons`, `libcal`, `localist`, `jsonld_sitemap`, `jsonld_page` (`typicalAgeRange`) and `json_feed` (field `ages`) |
| `only_free` | true: only events that the source calls free (or whose price is 0). An event without a word about its price is left out, so set it at a source that gives prices |
| `exclude_paid` | true: events with a price are left out. One without a word about its price, or where it depends ("free for members", a donation), is taken |
| `include_title` | An event that matches is taken whatever the title and category filters say (not the filters on place, time, ages and price) |

A filter never deletes: an entry that is in the calendar stays when you add a filter. When an event that has an
entry moves out of the filters on place, time, ages or price (a concert is put off to the afternoon), its entry is
still kept current. In a mirror calendar the entry is deleted in both cases.

## `[[calendar.source]]`

Common keys: `id` (`[a-z0-9-]`, unique in the calendar, part of each item's key; do not change it
later), `name`, `type`, `priority` (higher wins in a merge), `organizer`, `enabled` (default
true), `allow_empty` (default false), `max_events` (2000: a source that yields more counts as
failed), `robots_unavailable_ok` (default false: a robots.txt that answers 5xx or not at all, or
that is no readable text, stops nothing: the rules of its last copy in the cache count, without one there are none;
some feed hosts serve only the feed paths; a robots.txt that can be read is still obeyed), and the filter keys above.

An event that lasts longer than 31 days (an exhibition, a season) is left out; the log says how many. One
that is in the calendar already and then becomes longer keeps the entries it has, unchanged, as long as its
source lists it (an info line `too_long_kept`): a new date or a cancellation of it does not reach them until
it is short enough again.

| Type | Keys |
|---|---|
| `civicplus_calendar` | `base_url`, `[calendar.source.categories]` (`CID = "name"`), `months_ahead` (4), `detail_pages` (true), `detail_max_age_hours` (72), `max_page_bytes` (2 MiB: a longer HTML page is not read), `website` (link for events without a page of their own) |
| `jsonld_sitemap` | `sitemap_url`, `page_max_age_hours` (12), `skip_lastmod_older_than_days` (400), `use_offers` (false: take the price from `offers`), `use_description` (true), `allowed_hosts` (other hosts whose pages the sitemap may list; default none), `max_pages` (300 per run), `max_events_per_page` (50), `max_page_bytes` (2 MiB, as for `civicplus_calendar`). Sitemap indexes are not read: use a `urlset` sitemap that lists the pages (it may be a `.gz` file) |
| `tribe_events` | `base_url`, `times_are_local` (true), `max_pages` (5) |
| `librarycalendar_json` | `feed_url`, `include_program_types` (empty = all), `venue`, `address` (used when an event names only the branch) |
| `ics_feed` | `feed_url`, `site_url` (link for events without their own URL), `max_feed_bytes` (5 MiB), `use_description` (true), `keep_alarms` (false: copy up to three relative display alarms such as `TRIGGER:-PT15M`), `keep_uids` (false, see below), `venue` and `address` (the place of an event for which the feed names none, for `only_venue` too. An event with a place keeps its own, and when two sources list one event, a place that a feed names goes before these. Two of these without a word in common keep events of the same title and time apart, so give every source that can list the same event the same place. `only_venue` judges the event of each source by itself before that, so a named place that it leaves out cannot go first), `times_are_local` (false: true ignores the time zone that the feed gives, see ["Times that are hours off"](sources.md#times-that-are-hours-off)), `robots_disallow_ok` (false: true reads the `feed_url` although robots.txt refuses it, see ["Google calendars"](sources.md#google-calendars)) |
| `legistar`, `civicclerk`, `escribe`, `iqm2` | `client` (the town's name in the site's address), `website` (link for events without a page of their own, in `civicclerk` of every entry), `days_ahead` (the calendar's `horizon_days`: ask for fewer days), `use_description` (true, not for `escribe`, which gives no description), `max_feed_bytes` (5 MiB); `max_pages` (`legistar` 5 pages of 500 meetings, `civicclerk` 20 pages of 15) |
| `communico` | `base_url`, `address` (the library's address, the feed has none), `website` (link for events without a page of their own), `days_ahead` (60), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `localist` | `base_url`, `website` (link for events without a page of their own), `days_ahead` (60), `max_pages` (20 pages of 100), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `bibliocommons` | `client`, `website` (link for events without a page of their own), `days_ahead` (30), `max_pages` (20 pages of 50), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `nps_events` | `park_codes`, `api_key_file` or `api_key_env`, `website` (link for events without a page of their own), `days_ahead` (30), `max_pages` (20 pages of 50), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `revize_calendar` | `base_url`, `webspace`, `cms_host` (`cms6.revize.com`), `website` (link for events that name no website of their own), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `libcal` | `base_url`, `calendar_id` (all), `website` (link for events without a page of their own), `days_ahead` (60), `max_pages` (20 pages of 48), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `assabet` | `client`, `days_ahead` (60), `use_description` (true), `use_offers` (false: true adds the price from `offers` to the entry as a line `Cost:`), `max_feed_bytes` (5 MiB) |
| `recdesk` | `client`, `event_types` (`['P']`), `website` (link for events without a page of their own), `days_ahead` (60), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `myrec` | `client`, `website` (link for events without a page of their own), `days_ahead` (60), `max_feed_bytes` (5 MiB) |
| `mobilize` | `organization` (a number), `website` (link for events without a page of their own), `days_ahead` (60), `max_pages` (10 pages of 100), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `boardbook` | `organization` (a number), `website` (link for events without a page of their own), `max_feed_bytes` (5 MiB) |
| `oparl` | `system_url`, `body` (needed when the server has several), `website` (link of every entry, the events have no pages), `changed_months` (12), `max_pages` (200), `page_max_age_hours` (12), `max_feed_bytes` (5 MiB) |
| `apptegy` | `organization` (a number), `website` (link of every entry, the events have no pages), `days_ahead` (120), `times_are_local` (false: the offset the site sends counts; true takes the clock time in the calendar's zone), `max_pages` (20 pages of 20), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `mlb_schedule`, `nhl_schedule` | `team`, `website` (link for events without a page of their own), `show_scores` (false: true adds the result to the title of a finished game; for games of the last days set the calendar's `past_days`), `days_ahead` (`mlb_schedule`), `use_description` (`mlb_schedule`, true), `max_feed_bytes` (5 MiB) |
| `jsonld_page` | `page_url`, `page_max_age_hours` (3), `max_events_per_page` (200), `max_page_bytes`, `use_offers`, `use_description` (the last three as for `jsonld_sitemap`) |
| `rss_feed` | `feed_url`, `date_from`, `day_first` (false: 5/6/2027 is May 6), `times_are_local` (false: true ignores a wrong time zone in the feed), `site_url` (link for events without their own), `website` (link for events without a page of their own), `use_description` (true), `max_feed_bytes` (5 MiB) |
| `json_feed` | `feed_url`, `items`, `[calendar.source.fields]`, `days_ahead`, `day_first`, `times_are_local`, `site_url` (link for events without their own), `website` (link for events without a page of their own), `use_description`, `max_feed_bytes` (as above) |

### `website` and `site_url`

These are two keys with two meanings. An entry has a link, which a calendar app shows as its URL. Its text can have a
line `Website:`, and it has a link for each source under `Source:`.

- `website` gives the text of every event of the source the line `Website:`. It is the link of an entry only when the
  event has no page of its own. A page for many events is not such a page: the list of all meetings, the calendar page,
  or the schedule of the league. The events of `civicclerk`, `oparl`, and `apptegy` never have a page, so each entry
  links to `website`.
- In `localist`, `nps_events`, and `revize_calendar` an event can name a website of its own. That one comes first, in
  the link and in the line. An event of `localist` or `nps_events` that names none links to its page, and `website` only
  gives it the line `Website:`. An event of `revize_calendar` that names none has no page, so it links to `website`.
  When it repeats, it gets no line `Website:`.
- `site_url` is only for events without a link of their own. The entry links to it, it stands under `Source:`, and there
  is no line `Website:` for it. An event with a link keeps its link.

With both keys in a `json_feed` or `rss_feed`, an event without a link gets `site_url` as its link, and `website` only
gives every event the line `Website:`. Without `site_url`, and in the other types, `website` stands under `Source:` when
an event has no link.

An entry that comes from several sources links to `website` only when none of them has a link for the event itself. When
there are several such links, the source with the higher `priority` gives it. One exception: a website that an event
names can go before the page of an event whose source has no key `website`.

## The promise of 1.0.0

From 1.0.0 on and in every 1.x release:

- No key is removed, and no key changes its meaning. A config that loads keeps loading.
- The names of the source types stay as they are.
- New keys and new source types may come.
- A default changes only with a line under "Changed" in the [changelog](../CHANGELOG.md).

Two values in your config are yours to keep: never change the `name` of a calendar or the `id` of a source later.
towncal knows the calendar and its events by them.

## Older names

These keys have a new name. The old name means the same and works in every 1.x release. `run`, `provision`, and
`status` name it in a line `level=info config_old_key key=url table=[[calendar.source]] use=feed_url`, and on a terminal
in a plain sentence. The old and the new name together in one source are an error.

| Older name | Name now | Where |
|---|---|---|
| `url` | `feed_url` | `json_feed` |

## Taking over a calendar that another importer filled

If a collection already holds the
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
  skipped by its back-off, is disabled, came back empty, had parse errors or dropped suspiciously
  (a big drop is held for 3 days of runs that all show it, or until `run --force`), and the run is not
  `--offline`. Otherwise the deletes wait for a good run (an info line `mirror_delete_held` says why). They
  also wait when a source stopped at `max_pages` or `max_events_per_page`, because an event behind the
  limit is not gone; when one of its pages could not be read (a page that answers 404 or 410 is gone, and
  so is its event; many at once count as a big drop; the page of a CivicPlus event does not count, the list
  says what is on); when the state is new or was lost, so that the usual number of items is not known (when
  the source also lists under 30% of the events that the calendar has of it, that is a big drop); and when
  the calendar did not take every write of the run (`mirror_delete_held ... runs=N`, a warning in every 4th
  run in a row: look for the `write_failed` line);
- not from an iCalendar feed without its last line `END:VCALENDAR` (info line `no_calendar_end`): its events
  are read, but it may have been cut off between two of them, so nothing is deleted while that lasts (up to 7
  days longer when the site's answer "not modified" hides that the end is there again);
- for its own entries (with `X-EVENT-SYNC-KEYS`), never for items another client made;
- for entries from today on, or within `past_days`; older history is frozen and never deleted;
- not for the entries of an event that became longer than 31 days (or whose end date has a typing error): its
  source still lists it, so they stay as they are until it is short enough again or leaves the source;
- not with `only_venue` for the entries of a CivicPlus event whose dates changed while its page, which names the
  place, cannot be read (info line `place_unknown_kept`): they stay as they are until the page can be read;
- within `max_changes_per_run`, counted together with the writes.

`towncal run --dry-run` lists each delete as `WOULD DELETE ...`; a real run prints `DELETE ...`
and logs an info line `delete calendar=... uid=... day=... title=[...]` for each. Every run of
such a calendar prints a warning on stderr and logs an info line `mirror_delete calendar=... on`.
To stop deleting, remove the key or set it to false.

On a terminal the result of the run says how many entries no source listed and why they stay for now, as in
`Listed by no source in this run: 2 entries. They stay for now, because not every source was read.` The entries of a
source that failed or was skipped are not among them: the result names that source and says that its events stay.
The number `entries=` in the line `mirror_delete_held` counts them as well, because no source that was read lists them.

## Logging

`towncal run` prints the planned and written changes to stdout, then for each calendar the result in plain words:
what changed, where the calendar is, what could not be read and how to try again.

The lines for programs go to stderr as `towncal: level=<ok|info|warn|crit> <event> key=value ...`; a `summary`
line per calendar ends each run. With `syslog = true` the same lines also go to the local syslog
(not during `--dry-run` or `status`). Point your monitoring at `level=warn` and `level=crit`.

**On a terminal** only the lines `level=warn` and `level=crit` are shown, so that the changes and the result are easy to
read. One plain line says that towncal reads the sources of a calendar, because a site that asks for pauses can take
minutes. `towncal run --verbose` and `towncal provision --verbose` show all of them. When stderr is a file or a pipe,
as with cron, and in syslog, all lines are always there, with or without `--verbose`. The info lines that the README
and the files in `docs/` name are among them.

A dry run on a terminal and `towncal status` say in the same words how many events a source lists and how many are
taken. An event page that is gone (404 or 410) is not among the listed ones. The two differ in these cases:

- After a big drop (`source_suspicious`) `towncal status` names the usual number, which the next runs compare with. The
  dry run names what the source lists now.
- `towncal status` shows the last good read of a run that saved its state. A dry run and a run with `--offline` do not
  change it.

The number `items=` in the line `source` is what the run looked at, with the event pages that are gone.

**On FreeBSD set `syslog_facility = "daemon"`**; the lines are then in `/var/log/daemon.log`. `level=ok` and
`level=info` are sent with the priority `info`, and FreeBSD's standard `/etc/syslog.conf` keeps nothing below
`notice` of the default facility `user`: only the warnings and errors arrive, in `/var/log/messages`. (A line
`user.info` with a file of its own in `syslog.conf` does it as well.)

| Run | `summary` line | Exit code |
|---|---|---|
| Every source was read, changes or not | `level=ok` | 0 |
| A source waits after an earlier failure, none failed now | `level=info` | 0 |
| Some sources failed, others were read | `level=info`; `source_failed` is `level=warn` from the 4th failure in a row (`source_alert_after`) | 1 |
| No source could be read | `level=warn` | 1 |
| A write failed | `level=warn` | 1 |
| Over the limit of changes, nothing written | no summary, `level=warn too_many_changes` | 1 |

A key or token in the address of a feed is shown as `...` in all these lines.

## Status for programs

`towncal status` is for people, and its words can change. A program reads `towncal status --json`, also with
`--calendar NAME`. It prints one JSON object on stdout. The warnings about the config stay on stderr. The exit codes are
those of `towncal status`: 0 also when a source fails, and 3 for a config that cannot be read.

These names stay, and so does what they mean. A later version may add names, so a program should skip those that it does
not know. Times are in UTC, such as `2027-05-04T10:00:00Z`. `null` means that the value is not known, or that there is
none.

| Name | What it is |
|---|---|
| `format` | 1. Another number would mean that names have changed |
| `calendars` | The calendars in the order of the config, each with the names of the next table |
| `hosts` | The sites that asked towncal to wait and still have time left, each with `host` and `blocked_until` |
| `host` | The name of such a site |
| `blocked_until` | When towncal may ask it again |

For each calendar:

| Name | What it is |
|---|---|
| `name`, `target` | Its `name`, and its `collection` or `file` |
| `last_attempt`, `last_success` | When the last run began, and when the last one ended that could write all its changes. A source may have failed in both |
| `caldav_failures` | In how many runs in a row the CalDAV server failed, `null` for a calendar in a file |
| `blocked_changes` | How many changes the limit held back, until a later run comes to its end. Else 0 |
| `last_counts` | The numbers of the last run that came to its end, by the names of the `summary` line |
| `sources` | Its sources in the order of the config, each with the names of the next table |

For each source:

| Name | What it is |
|---|---|
| `id` | Its `id` |
| `last_ok` | When it was last read well |
| `failures` | How many times in a row it has failed since then |
| `items`, `kept` | How many events it listed at the last good read, and how many were taken |
| `error` | Why it failed the last time, `null` after a good read |
| `next_try` | Until when it has a pause after a failure |

After a big drop (`source_suspicious`) `items` is the usual number, which the next runs compare with. In versions up to
0.8.0 `towncal status` printed the same values as `last counts:`, `ok=`, `failures=`, `items=`, `kept=`, and `error=`.

## CalDAV servers

No server? See ["A calendar in a file"](../README.md#a-calendar-in-a-file).

Tested with a user `alice` and a calendar `mytown` (December 2026):

| Server | `caldav_url` | `collection` |
|---|---|---|
| [Radicale](https://radicale.org/) 3.9 | `http://127.0.0.1:5232` | `/alice/mytown/` |
| [Nextcloud](https://nextcloud.com/) 35 | `https://cloud.example.org/remote.php/dav` | `/calendars/alice/mytown/` |
| [Baïkal](https://sabre.io/baikal/) 0.13 | `https://dav.example.org/dav.php` | `/calendars/alice/mytown/` |
| [Xandikos](https://www.xandikos.org/) 0.4 | `http://127.0.0.1:8080` | `/alice/calendars/mytown/` |

`towncal provision` makes the calendar. On Nextcloud use an app password (Settings, Security), which also works when
the account has a second factor. Set Baïkal's "WebDAV authentication type" to "Basic" (its default is "Digest",
which towncal does not know). Xandikos asks for no password itself: keep it on 127.0.0.1 or behind a web server that
does.

towncal uses plain CalDAV (PROPFIND, MKCALENDAR, PROPPATCH, REPORT calendar-query, PUT with If-Match /
If-None-Match, and DELETE for `mirror_delete` only), so other servers should work. `tests/test_own_server.py`
tries yours: it makes a calendar of its own there and removes it. Reports are welcome
([`CONTRIBUTING.md`](../CONTRIBUTING.md)).
