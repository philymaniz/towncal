# How it works

What [towncal](../README.md) does in a run, step by step, and the rules that it keeps.

1. **Fetch** each source politely: robots.txt is obeyed (also `Crawl-delay`; the one exception is a
   calendar address for which you set `robots_disallow_ok`, see
   ["Google calendars"](sources.md#google-calendars)), one request at a time
   per site with at least `min_delay` seconds (default 3) between them, conditional GET (ETag /
   Last-Modified) with a local cache, 3 tries on network errors and `5xx` answers, and a `429` / `503`
   stops that site for the time in its `Retry-After`, at least 10 minutes (an hour when it names none).
   A failing source is retried after 1, 2, 4 ... 24 hours, and so is one event page of many that fails, with one
   try each time (a page that is read less often than once a day: up to its own age limit). `towncal run --force`
   asks at once, also for each page that waits, with one try; a waiting page that is gone (404) then counts as
   gone no sooner than without `--force`. The User-Agent says what the client is (`towncal/<version>`; set your own
   contact in `user_agent` if you like).
2. **Parse** into occurrences, one per day. A multi-day event becomes one entry per day, with that
   day's hours when they are published ("3pm-8pm" both days). A date without a time becomes an
   all-day entry that says "Time not announced". Nothing is guessed. A JSON-LD date without a time
   (`"startDate": "2026-12-19"`) is an all-day entry too. Every schema.org `Event` on a page counts
   (also subtypes such as `MusicEvent`, and `@graph` lists).
3. **Filter** with the title and category regexes of the config.
4. **Merge**: the same event published by several sources (same day, similar title, times within
   3 hours, places that share a significant word or one side without a place) becomes one entry.
   A place from the config of an `ics_feed` never speaks against a named one, and the named one goes before it.
   The source with the highest `priority` (usually the organizer) wins for each field; the others
   fill in what is missing. Two same-title sessions at different venues stay two entries. An
   event is matched to an entry already in the calendar the same way. Each merge is logged as an
   info line `merge key=... into=... score=...`. Rain dates are attached to their event.
5. **Write** over CalDAV: new entries with `If-None-Match: *`, changes with `If-Match: <etag>`. An
   entry is rewritten only when its content changes. The UID is fixed for life, so a moved or
   renamed event is updated, not duplicated. No alarms are ever added. A JSON-LD event is known by
   its own `url` or `@id`, else by the full page URL; when that only matches a past entry, a
   future date is a new entry (next year's edition on the same page), and the past one stays.
   A calendar with `file` goes through the same steps, only the last one writes a file.

## Safety rules

These are built in, not settings (the one exception is the opt-in `mirror_delete`, see
["Mirror calendars"](configuration.md#mirror-calendars-mirror_delete)):

- **Never deletes.** An event that disappears from a source is only counted as `missing`. A
  cancellation is shown only when a source says so: the title gets `CANCELLED: ` and the status
  `CANCELLED` (postponed: `POSTPONED: ` and `TENTATIVE`).
- **Writes only its own items**: only to `<collection>/<32 hex>.ics` inside the configured
  collection, and only to items that carry its marker property `X-EVENT-SYNC-KEYS`. Entries you
  add to the calendar yourself are left alone. Do not edit an entry of towncal: your text is gone as soon as the event
  changes at its source or an update of towncal writes the entry again.
- **Past events are frozen**: they are not rewritten. When the event of a past entry was read again, such as the first
  day of a fair that is still on, the result of the run counts that entry in `as before`, together with the entries
  whose event was read and found unchanged.
- **A failed or empty source changes nothing**: entries that depend on it are held as they are, and the result of
  the run counts them as `kept, source not reached`. An
  answer that breaks off (shorter than announced, an iCalendar feed that ends inside an entry: `the iCalendar
  file is cut off`, an HTML page without a named length that had its `</html>` in the last 7 days and lacks it
  now) is a failure, not a feed with fewer events. Such a page is asked for no more often than a good one; after 7
  days without the tag it is believed, and `mirror_delete` then deletes what it no longer lists. When one event page of
  a `jsonld_sitemap` or `civicplus_calendar` source cannot be read now, or a maintenance page came in place of a
  CivicPlus event, its last good copy is used (`page_unavailable`; while the fault lasts the line comes once a week, but
  in every run for a `jsonld_sitemap` page that is gone or a site that asks to wait). A page that is back is read by
  itself, normally within a day. A source that suddenly returns under 30% of its usual number of items is reported
  (`source_suspicious`), and so is a sitemap of which 3 or more pages, over 30%, are suddenly gone (404 or 410). The old
  number stays the one to compare with until the drop has lasted 3 days of good reads, or until `towncal run --force`;
  then `source_drop_accepted` and the new number counts. Set `allow_empty = true` for a source that is often empty. One
  exception: when a working source of higher priority than every failed source of an entry says *cancelled* or
  *postponed*, only the status of the stored entry changes; the failed source's details stay.
- **Change-count limits**: more planned writes than `max_changes_per_run` (default 60; the first
  import `max_initial_import`, default 200) means no writes at all and a `too_many_changes`
  warning. What to do then is in ["Over the limit"](#over-the-limit).
- **If-Match / If-None-Match on every write**: towncal never overwrites a change it has not seen.
- **A calendar file is replaced in one step**, and only when its content changes: a reader never gets half
  a file, and after a full disk the old one is still there. A file that towncal did not write, or that is
  damaged, is left alone with an error line `calendar_file`.
- **A server that fails in the middle**: what it refused is written by the next run, and nothing is lost or
  written twice. After three writes in a row without any answer the run stops writing (`caldav_gone`).
- One run at a time (a lock file in the state directory); the CalDAV password is never printed or
  logged. A damaged state file stops no run: a warning `state_damaged`, and it starts again; the damaged one is
  kept as `state.json.damaged`.
- **Untrusted URLs**: only `http` and `https` URLs are accepted (in the config and when fetching).
  A host that resolves to a loopback, private, link-local or other non-public address is refused,
  also as a redirect target, unless you list it in `allow_private_hosts` (the CalDAV server is a
  separate client and may be local). Sitemap pages are read only on the sitemap's own host, The
  Events Calendar paging stays on its site, and the numbers of pages and events are capped.
  `URL` properties are written only for valid http(s) URLs. The address actually connected to is
  checked too, so a host whose DNS answer changes between the check and the connection is still
  refused (NAT64 addresses `64:ff9b::/96` are judged by their IPv4 part).
- **Bounded work**: an HTML page over `max_page_bytes` (2 MiB) and any answer over 16 MiB or longer than
  5 minutes under way is not read, HTML is parsed in linear time, an event that spans more than 31 days is
  left out (`too_long`), and no request starts after `run_deadline_minutes` (45), so a run never holds the
  lock for hours.
- **Clean text**: control and line-separator characters from a source become spaces in the
  calendar and escapes in the log, so source text cannot add properties or log lines.
- An entry at a href that is not `<32 hex>.ics` (made by another client or renamed by the server)
  is never written: warning `foreign_href`, the run goes on.
- `caldav_url` must be `http` or `https`; plain `http` (the password in clear) only to a loopback
  host, unless `allow_insecure_caldav = true`.

As a second barrier, give towncal a CalDAV account of its own that can write only this one
calendar (on Radicale: a `[rights]` section for that user and collection).

### Over the limit

A change that is right can be over the limit too, such as a new season or an update of towncal that gives many entries
another link. Then:

1. Look at `towncal run --dry-run`. It writes nothing and lists each change as `WOULD ADD`, `WOULD UPDATE`, or
   `WOULD DELETE`. Only a calendar with `mirror_delete` has deletes.
2. Compare the number of changes and the deletes with what you expect. An update that gives the entries of one source
   another link, for one, changes about as many entries as that source has in the calendar, and deletes none. When the
   numbers or the list are not what you expect, stop here.
3. Do the next three steps while no scheduled run can start: between two of them, or with the schedule switched off
   (`towncal schedule --remove`, and `towncal schedule` when you are done, or stop and start a timer of your own).
   A scheduled run would work with the raised limit too, and write what you have not looked at.
4. Set `max_changes_per_run` in the config, of that one calendar only, above the number that the run names. In the first
   run the key is `max_initial_import`. Another dry run now ends with the number of events that it would add, change,
   and delete.
5. Run `towncal run` once, without `--force`.
6. Set the key back.

All other safety rules hold in that run. A source that fails still changes nothing, and nothing is deleted while one is
down.

`towncal run --force` is not the way for this, because it lifts the limit and does two more things:

- It asks a source that has a pause after a failure at once.
- It believes that a source with far fewer events than before is right. With `mirror_delete` the entries of the other
  events are then deleted, when every source was read.

Use it only when you want all of that. It does not ask a site that told towncal to wait (`Retry-After`).
