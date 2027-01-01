# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""The examples in examples/: each config runs as it is, reads the made-up feeds of examples/feeds, and gives the
calendar in examples/expected. tests/fixtures has the schedule of the team as it is later, with the calendar that the
next run makes of it. No network.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import glob
import io
import os
import re
import tempfile
import unittest
import urllib.parse
from unittest import mock

from test_towncal import ROOT, es

EXAMPLES = os.path.join(ROOT, "examples")
FEEDS = os.path.join(EXAMPLES, "feeds")
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
NAMES = ("library", "team", "town")


def read(*path):
    """The bytes of a file."""
    with open(os.path.join(*path), "rb") as f:
        return f.read()


def plain(calendar):
    """A calendar without what differs from run to run: the time stamps and the version of towncal."""
    calendar = re.sub(rb"(?m)^(DTSTAMP|CREATED|LAST-MODIFIED):.*\n", b"", calendar)
    return re.sub(rb"(?m)^(PRODID:-//towncal//towncal ).*(//EN\r)$", rb"\1\2", calendar).decode()


class TestExamples(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = os.path.join(tmp.name, "towncal-example")
        os.mkdir(self.folder)                            # as examples/README.md says
        self.changed = {}                                # name of a feed -> its later content
        self.asked = set()
        for patch in (mock.patch.dict(os.environ, {"HOME": tmp.name}),
                      mock.patch.object(es.Fetcher, "_wait", lambda *_a: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def web(self, url, _headers, _timeout):
        """The local web server of examples/README.md."""
        name = urllib.parse.urlsplit(url).path[1:]
        if name == "robots.txt":
            return 404, {}, b""
        self.asked.add(name)
        return 200, {}, self.changed.get(name) or read(FEEDS, name)

    def run_example(self, name):
        """The output of a run that has to go well."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = es.main(["--config", os.path.join(EXAMPLES, name + ".toml"), "run"], transport=self.web, environ={})
        self.assertEqual(rc, 0, err.getvalue())
        self.assertNotIn("level=warn", err.getvalue())
        return out.getvalue()

    def test_each_example_gives_its_calendar(self):
        self.assertEqual(sorted(os.path.basename(x)[:-5] for x in glob.glob(EXAMPLES + "/*.toml")), list(NAMES))
        readme = read(EXAMPLES, "README.md").decode()
        for name in NAMES:
            with self.subTest(example=name):
                want = read(EXAMPLES, "expected", name + ".ics")
                result = self.run_example(name).splitlines()[-2]
                self.assertIn(": %d events added, 0 changed, 0 as before." % want.count(b"BEGIN:VEVENT"), result)
                self.assertIn(result, readme)
                got = read(self.folder, name + ".ics")
                self.assertEqual(plain(got), plain(want))
                self.assertIn(": 0 events added, 0 changed, ", self.run_example(name))
                self.assertEqual(read(self.folder, name + ".ics"), got)
        self.assertEqual(self.asked, set(os.listdir(FEEDS)))     # no feed that no example reads

    def test_the_schedule_of_the_team_changes(self):
        """One game gets its score, one moves, one is cancelled, one leaves the schedule, and one is new."""
        self.run_example("team")
        self.changed["team-schedule.ics"] = read(FIXTURES, "team-schedule-changed.ics")
        self.assertIn("Exampleton Otters: 1 event added, 3 changed, 1 deleted, 0 as before.", self.run_example("team"))
        self.assertEqual(plain(read(self.folder, "team.ics")), plain(read(FIXTURES, "team-calendar-changed.ics")))


if __name__ == "__main__":
    unittest.main()
