# Contributing

Issues and pull requests are welcome, especially new source types that towns and libraries use and
reports of CalDAV servers other than Radicale that towncal works (or fails) with.

- Run the tests before you send a change: `python3 -m unittest discover -s tests` (no network
  needed). The CI runs the same on Python 3.11, 3.13 and 3.14. `tests/test_radicale_integration.py`
  runs only when the `radicale` package is installed; please run it when you touch the CalDAV code.
- Keep it to the Python standard library and one module (`towncal.py`). The tool is meant to be
  copied onto a small server and run from cron or a systemd timer.
- Keep the safety rules (README.md "Safety rules"): no DELETE, writes only to its own items,
  past events frozen, a failed or empty source changes nothing, the change-count limit,
  If-Match / If-None-Match on every write. A change that loosens one of them needs a good reason
  and a test.
- Be polite to the sites: obey robots.txt, keep the default pacing and the cache, and do not add a
  source type that needs a login, an API key or getting around a block.
- Test fixtures must be made up. Do not paste real pages with real people's names, addresses or
  phone numbers; copy the shape and invent the content.
- Contributions are accepted under the project's licence, GPL version 3 or later (`LICENSE`).
