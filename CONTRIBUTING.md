# Contributing

Issues and pull requests are welcome, especially new source types that towns and libraries use and
reports of CalDAV servers other than Radicale that towncal works (or fails) with.

- Run the tests before you send a change: `python3 -m unittest discover -s tests` (no network
  needed). The CI runs the same on Python 3.11, 3.13 and 3.14. `tests/test_radicale_integration.py`
  runs only when the `radicale` package is installed; please run it when you touch the CalDAV code.
- Keep it to the Python standard library and one module (`towncal.py`). The tool is meant to be
  copied onto a small server and run from cron or a systemd timer.
- Keep the safety rules (README.md "Safety rules"): no DELETE (but for `mirror_delete`), writes only to its own items,
  past events frozen, a failed or empty source changes nothing, the change-count limit,
  If-Match / If-None-Match on every write. A change that loosens one of them needs a good reason
  and a test.
- Be polite to the sites: obey robots.txt, keep the default pacing and the cache, and do not add a
  source type that needs a login or getting around a block.
- A source type may need an API key when the key is free, the user gets it in their own name and the
  provider offers it for this use. It is read with `read_api_key` (a private file or an environment
  variable), sent as a header to that provider only, and never logged. No shared or built-in keys.
- Only the user can decide to read an address that robots.txt refuses, for one address they wrote
  themselves (`robots_disallow_ok`, `ics_feed` only, off by default). No other type gets that setting,
  and `towncal discover` never uses it.
- Test fixtures must be made up. Do not paste real pages with real people's names, addresses or
  phone numbers; copy the shape and invent the content.
- Contributions are accepted under the project's licence, GPL version 3 or later (`LICENSE`).
