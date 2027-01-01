# Contributing

Issues and pull requests are welcome, especially new source types that towns and libraries use and
reports of systems and CalDAV servers that are not in ["What it supports"](README.md#what-it-supports) yet.

## How a change comes in

1. **One branch for each bug or feature.** For a bigger change open an issue first, so that no work is lost. What
   towncal leaves out on purpose is in ["What it does not do"](README.md#what-it-does-not-do).
2. **Run the tests**: `python3 -m unittest discover -s tests` (no network needed). A bug gets a test that fails without
   the fix. `python3 tests/fake_machines.py` starts a fake town and a fake CalDAV server to try a change by hand, and
   both misbehave when you tell them to. `tests/test_radicale_integration.py` runs only when the `radicale` package is installed. Please run it when
   you touch the CalDAV code.
3. **Write it down**: the document that describes the changed part, and a line in `CHANGELOG.md` under "Unreleased".
4. **Open a pull request.** Its template asks what goes wrong today, what changes, for the result of the tests, for the
   known limits, for what you could not test, and for the help of an AI tool.
5. **The automatic tests run** on every supported Python version, and the change is reviewed. `main` is protected: it
   takes only pull requests, and only when these tests pass.

The same way holds for the author's own changes. Each has its own branch and is reviewed before it is taken, and they
come to GitHub together, as one pull request for each release.

## Rules for the code

- Keep it to the Python standard library and one module (`towncal.py`). The tool is meant to be
  copied onto a small server and run from cron or a systemd timer.
- Keep the [safety rules](docs/how-it-works.md#safety-rules): no DELETE (but for `mirror_delete`), writes only to its
  own items, past events frozen, a failed or empty source changes nothing, the change-count limit,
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
  phone numbers; copy the shape and invent the content. A short one stays in the test, a whole feed or calendar goes
  into `tests/fixtures/`.
- Contributions are accepted under the project's licence, GPL version 3 or later (`LICENSE`).

## How a release is made

1. The version is raised in `towncal.py` and `pyproject.toml`, and the changelog moves "Unreleased" under it. What a
   user has to do after the update comes first.
2. towncal is installed on a clean system: `python3 tests/clean_install.py` installs it with pip into a new virtual
   environment and runs the examples with it. The quick start of the README is tried there by hand.
3. When the change touches writing or deleting, it runs against a calendar on a real server that may be thrown away,
   never against one in use. These commands test additions, updates, deletions, and a failed feed with a Radicale that
   they start and stop:

   ```
   python3 -m venv ~/radicale-venv
   ~/radicale-venv/bin/pip install radicale
   ~/radicale-venv/bin/python -m unittest discover -v -s tests -p "test_radicale*.py"
   ```

   `tests/test_own_server.py` does it with another server. It makes a calendar there and removes it.
4. The release comes to `main` as a pull request with passing tests. The tag is set on `main`, and the release page has
   the text of the changelog.
5. The published archive is installed as well: `python3 tests/clean_install.py` with the address of the archive.

A big change gets a prerelease first, with a tag such as `v1.0.0-rc.1`. There are no lasting alpha or beta branches.
