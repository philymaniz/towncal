# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Config keys that towncal does not read are named in a warning, and the lists of known keys are complete.

Run:  python3 -m unittest discover -s tests
"""
import ast
import contextlib
import io
import os
import re
import tempfile
import tomllib
import unittest
from unittest import mock

from test_ics_feed import FEED, feed, game
from test_towncal import PASSWORD, ROOT, Capture, Dav, Web, es

BASE = """
%(top)s
[global]
caldav_url = "http://127.0.0.1:5232"
caldav_user = "towncal"
state_dir = "%(dir)s/state"
%(glob)s
[[calendar]]
name = "town"
display_name = "Town"
timezone = "America/New_York"
%(target)s
%(cal)s
[calendar.filters]
%(filters)s
[[calendar.source]]
id = "team"
type = "ics_feed"
feed_url = "%(feed)s"
%(source)s
"""


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


class TestWarnings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def main(self, *argv, collection=False, handlers=None, **parts):
        """(exit code, the config_unknown_key lines, all of stderr) of one call."""
        text = BASE % {"top": "", "glob": "", "cal": "", "filters": "", "source": "", "dir": self.dir, "feed": FEED,
                       "target": 'collection = "/u/town/"' if collection else 'file = "%s/town.ics"' % self.dir, **parts}
        with open(self.dir + "/c.toml", "w") as f:
            f.write(text)
        day = (es.dt.date.today() + es.dt.timedelta(days=9)).strftime("%Y%m%d")
        web, err = Web({FEED: feed(game("g@example.org", "GAME", day + "T180000Z", day + "T190000Z"))}), io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                mock.patch.object(es.Fetcher, "_wait", lambda *a: None):
            rc = es.main(["--config", self.dir + "/c.toml", *argv], transport=web, dav_transport=Dav(),
                         environ={"TOWNCAL_PASSWORD": PASSWORD}, log_handlers=handlers)
        err = err.getvalue()
        return rc, re.findall(r"level=warn config_unknown_key (.*)", err), err

    def one(self, want, hint, **parts):
        """One key gives one line, in a run that otherwise works, and nowhere its value."""
        rc, lines, err = self.main("run", "--dry-run", **parts)
        self.assertEqual((rc, len(lines)), (0, 1), err)
        self.assertTrue(lines[0].startswith("key=" + want), lines)
        self.assertIn(hint, lines[0])
        self.assertNotIn("S3CRET", err)

    def test_top_level(self):
        self.one("state_dir table=top-level ", "belongs in [global]", top='state_dir = "S3CRET"')
        self.one("globl table=top-level ", "did you mean global?", top='[globl]\na = "S3CRET"')

    def test_global(self):
        self.one("min_dely_seconds table=[global] ", "did you mean min_delay?", glob='min_dely_seconds = "S3CRET"')
        self.one("mirror_delete table=[global] ", "belongs in [[calendar]]", glob="mirror_delete = true")
        self.one("caldav_password table=[global] ", "did you mean", glob='caldav_password = "S3CRET"')

    def test_calendar(self):
        self.one("mirror_delet table=[[calendar]] calendar=town ", "did you mean mirror_delete?", cal='mirror_delet = "S3CRET"')
        self.one("only_titel table=[[calendar]] calendar=town ", "", cal="only_titel = ['S3CRET']")
        self.one("only_title table=[[calendar]] calendar=town ", "belongs in [calendar.filters]", cal="only_title = ['S3CRET']")

    def test_filters(self):
        self.one("only_titel table=[calendar.filters] calendar=town ", "did you mean only_title?", filters="only_titel = ['S3CRET']")

    def test_source(self):
        self.one("exclude_titel table=[[calendar.source]] calendar=town source=team ", "did you mean exclude_title?",
                 source="exclude_titel = ['S3CRET']")
        self.one("max_page_bytes table=[[calendar.source]] calendar=town source=team ", "a source of type ics_feed does not have it",
                 source="max_page_bytes = 5")
        self.one("zzz table=[[calendar.source]] ", "no key has a name like it", source='zzz = "S3CRET"')

    def test_a_key_cannot_forge_a_line(self):
        _rc, lines, _err = self.main("run", "--dry-run", source='"a\\nlevel=crit x" = 1')
        self.assertIn("key=a\\nlevel=crit x table=", lines[0])

    def test_run_provision_and_status_say_it_and_do_their_work(self):
        for argv in (("provision",), ("run",), ("status",)):
            rc, lines, err = self.main(*argv, collection=True, filters="only_titel = ['x']")
            self.assertEqual(len(lines), 1, argv)
            self.assertEqual(rc, 2 if argv == ("run",) else 0, err)      # each call has a new, empty server
        syslog = Capture()
        rc, lines, _err = self.main("run", glob="min_dely = 1", handlers=[syslog])
        self.assertEqual((rc, len(lines), os.path.exists(self.dir + "/town.ics")), (0, 1, True))
        self.assertTrue(syslog.records[0].startswith("level=warn config_unknown_key key=min_dely "), syslog.records)

    def test_nothing_to_say_about_good_keys(self):
        self.assertEqual(self.main("run", glob="min_delay = 1", cal="past_days = 2", filters="only_free = false",
                                   source="only_times = ['sat-sun']\nkeep_alarms = true")[1], [])


class TestKnownKeys(unittest.TestCase):
    """The lists against the code and the documentation."""

    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(read("towncal.py"))
        cls.functions = {n.name: n for n in cls.tree.body if isinstance(n, ast.FunctionDef)}

    def keys_read(self, name, param, seen):
        """The keys that a function reads from its parameter, itself or in the functions it hands it to."""
        if (name, param) in seen or name not in self.functions:
            return set()
        seen.add((name, param))
        out = set()

        def is_param(x):
            return isinstance(x, ast.Name) and x.id == param
        for n in ast.walk(self.functions[name]):
            if isinstance(n, ast.Subscript) and is_param(n.value) and isinstance(n.slice, ast.Constant):
                out.add(n.slice.value)
            if not isinstance(n, ast.Call):
                continue
            if isinstance(n.func, ast.Attribute) and n.func.attr == "get" and is_param(n.func.value):
                out.add(n.args[0].value)
            if isinstance(n.func, ast.Name) and n.func.id in self.functions:
                params = [a.arg for a in self.functions[n.func.id].args.args]
                for i, a in enumerate(n.args):
                    if isinstance(a, ast.Call) and isinstance(a.func, ast.Name) and a.func.id == "dict" and a.args:
                        a = a.args[0]                    # dict(src, site_url=...)
                    if is_param(a):
                        out |= self.keys_read(n.func.id, params[i], seen)
        return out

    def test_every_source_type(self):
        self.assertEqual(set(es.SOURCE_KEYS), set(es.ADAPTERS))
        # what the shared iCalendar code reads and revize_calendar does not hand on from the config
        not_used = {"revize_calendar": {"feed_url", "site_url", "keep_alarms", "keep_uids", "venue", "address"},
                    **{typ: {"use_description"} for typ in NO_DESCRIPTION}}
        for typ, adapter in es.ADAPTERS.items():
            got = self.keys_read(adapter.__name__, "src", set()) - es.SOURCE_COMMON - not_used.get(typ, set())
            self.assertEqual(got, set(es.SOURCE_KEYS[typ]), typ)
            self.assertLessEqual(set(es.REQUIRED_KEYS[typ]), es.SOURCE_KEYS[typ], typ)

    def test_global_and_calendar(self):
        """Every key that the code reads from [global] or a calendar is known, and docs/configuration.md has them all."""
        code = read("towncal.py")
        for name, known in (("g", es.GLOBAL_KEYS), ("cal", es.CALENDAR_KEYS), ("c", es.CALENDAR_KEYS)):
            for fn in ("sync_calendar", "main", "load_config", "build_entry", "calendar_props", "check_calendar_file"):
                part = ast.get_source_segment(code, self.functions[fn])
                if name == "g" and fn == "build_entry":          # there g is a group
                    continue
                self.assertLessEqual(set(re.findall(r'\b%s(?:\.get\(|\[)"(\w+)"' % name, part)), known, (name, fn))
        page = read("docs/configuration.md")
        for key in es.GLOBAL_KEYS | es.CALENDAR_KEYS - {"filters", "source"} | es.ALL_FILTER_KEYS | es.SOURCE_COMMON | \
                frozenset().union(*es.SOURCE_KEYS.values()):
            self.assertRegex(page, r"`(?:\[calendar\.source\.)?%s\b" % key)

    def test_the_example_and_every_block_of_the_readme_and_docs(self):
        example = read("towncal.example.toml")
        # the blocks and keys that are commented out count too: people take the "#" away
        on = "\n".join(re.sub(r"^# ?", "", x) if re.match(r"# ?(?:\[|\w+ = )", x) else x for x in example.split("\n"))
        on = re.sub(r"(?m)^(file|password_env|mirror_delete) = .*$", "", on)
        pages = [read(x) for x in ("README.md", "docs/sources.md", "docs/configuration.md", "docs/how-it-works.md")]
        blocks = re.findall(r"(?ms)^```toml\n(.*?)^```", "\n".join(pages))
        self.assertGreaterEqual(len(blocks), 4)
        for text in [example, on] + blocks:
            got = tomllib.loads(text)
            if "calendar" not in got:                              # a few lines of one source
                self.assertIn("type", got)
                got = {"calendar": [{"source": [got]}]}
            if "calendar" in got and isinstance(got["calendar"], dict):
                got["calendar"] = [got["calendar"]]
            got.setdefault("global", {})
            for c in got["calendar"]:
                c.setdefault("name", "x")
                c.setdefault("source", [])
                for s in c["source"]:
                    s.setdefault("id", "x")
            self.assertEqual(es.unknown_keys(got), [], text[:200])


# types that read use_description in the shared code and never have a description
NO_DESCRIPTION = ("escribe", "myrec", "oparl", "boardbook", "nhl_schedule")


class TestKeysInTheDocumentation(unittest.TestCase):
    def test_the_row_of_a_type_names_every_key_of_the_type(self):
        part = read("docs/configuration.md").split("\n## `[[calendar.source]]`\n")[1].split("\n## ")[0]
        rows = [x.split(" | ", 1) for x in part.splitlines() if x.startswith("| `")]
        for typ, keys in es.SOURCE_KEYS.items():
            row, = [text for names, text in rows if "`%s`" % typ in names]
            for key in sorted(keys):
                with self.subTest(typ, key=key):
                    self.assertTrue(re.search(r"`(\[calendar\.source\.)?%s\b" % key, row), "not in the row")


if __name__ == "__main__":
    unittest.main()
