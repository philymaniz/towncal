# Security

Please report a security problem privately: use **Report a vulnerability** on this repository's
Security tab (private vulnerability reporting), not a public issue. Say what you found, how to
reproduce it and which version or commit. You will get an answer within a couple of weeks; this is
a one-person spare-time project.

What the tool trusts, so you know where a problem would matter:

- The config file is trusted (it names the CalDAV server, the collection and the sources). Keep it
  writable by its owner only.
- The CalDAV password is read from `password_file` (refused when the group or others can read or
  write it) or from an environment variable. It is sent only to `caldav_url` (HTTP Basic auth; use
  HTTPS for anything that is not on the same machine) and never printed or logged.
- An API key of a source (`nps_events`) is read the same way (`api_key_file` or `api_key_env`), sent
  only to that API over HTTPS, not to a redirect target, and never logged or cached. A key in the
  config itself is refused.
- Everything fetched from the sources is untrusted: HTML, XML sitemaps and JSON are parsed with the
  standard library, values are escaped into iCalendar text, and a source can only cause additions
  and updates of towncal's own items inside the configured collection (`<collection>/<32 hex>.ics`,
  items that carry `X-EVENT-SYNC-KEYS`), or in the calendar file. In a calendar with `mirror_delete` it can
  also cause the deletion of towncal's own items, within `max_changes_per_run`. A malformed source should make that source fail, never
  crash the run or touch other items.
- The CalDAV server is trusted to answer honestly; towncal still refuses to write outside the
  collection, sends DELETE only for a calendar with `mirror_delete`, and writes and deletes with
  If-Match / If-None-Match so it cannot overwrite a change it has not seen.
- The state directory (state, HTTP cache, lock file) should be private to the user that runs
  towncal; give the CalDAV account access to the one calendar towncal writes, nothing else.
