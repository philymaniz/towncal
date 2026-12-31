# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for "towncal setup": typed answers against made-up sites. What it writes must run as it is.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import io
import os
import re
import tempfile
import tomllib
import unittest
from unittest import mock

from test_discover import FEED, SOON, STAMP
from test_towncal import PASSWORD, Dav, es

TEAM = "https://team.example/schedule.ics"
SITES = {TEAM: FEED,
         "https://town.example/events": '<script type="application/ld+json">[%s]</script>' % ",".join(
             '{"@type": "Event", "name": "%s", "startDate": "%s", "url": "https://town.example/e/%d"}' % (n, STAMP, i)
             for i, n in enumerate(("Tree lighting", "Lantern walk"))) + '<a href="https://town.example/all.ics">iCal</a>',
         "https://town.example/all.ics": FEED.replace("UID:a", "UID:b").replace("Game night", "Book sale"),
         "https://plain.example": "<html><body>Welcome to our shop</body></html>"}


class TestSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.env = {"HOME": self.home, "TOWNCAL_PASSWORD": PASSWORD}
        self.conf = self.home + "/.config/towncal/towncal.toml"
        self.ics = self.home + "/family.ics"

    def main(self, argv, answers=(), dav=None):
        """(exit code, stdout with the questions, stderr) of one call; an answer may be an exception."""
        answers = iter(answers)
        out, err = io.StringIO(), io.StringIO()

        def transport(url, headers, timeout, data=None):
            """Serve SITES; everything else is a 404."""
            return (200, {}, SITES[url].encode()) if url in SITES else (404, {}, b"")

        def typed(question):
            """The next answer; no more of them is the end of the input."""
            out.write(question + "\n")
            a = next(answers, EOFError())
            if isinstance(a, BaseException):
                raise a
            return a

        with mock.patch.dict(os.environ, self.env), mock.patch("builtins.input", typed), \
                mock.patch.object(es.time, "sleep"), mock.patch.object(es.Fetcher, "_wait", lambda *a: None), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                mock.patch.object(es, "system_timezone", lambda: "America/New_York"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = es.main(argv, transport=transport, dav_transport=dav, environ=self.env)
        self.assertEqual(list(answers), [], "every answer was asked for:\n" + out.getvalue())
        return rc, out.getvalue(), err.getvalue()

    def files(self):
        """All files below the home folder."""
        return sorted(os.path.join(d, f)[len(self.home) + 1:] for d, _s, names in os.walk(self.home) for f in names)

    def config(self, path=None):
        with open(path or self.conf, "rb") as f:
            return tomllib.load(f)

    def test_a_file_then_two_runs_without_an_edit(self):
        rc, out, _err = self.main(["setup"], ["Our Family", "", TEAM, "town.example/events", "all", "", "", "", ""])
        self.assertEqual(rc, 0, out)
        cal, = self.config()["calendar"]
        self.assertEqual((cal["name"], cal["display_name"], cal["timezone"], cal["file"]),
                         ("our-family", "Our Family", "America/New_York", self.home + "/our-family.ics"))
        self.assertEqual([s["type"] for s in cal["source"]], ["ics_feed", "ics_feed", "jsonld_page"])
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)
        self.assertEqual(self.files(), [".config/towncal/towncal.toml"])
        self.assertIn("  towncal run --dry-run   # shows", out)
        rc, out, err = self.main(["run", "--dry-run"])
        self.assertEqual((rc, out.count("WOULD ADD")), (0, 4), err)
        for added, unchanged in ((4, 0), (0, 4)):
            rc, out, err = self.main(["run"])
            self.assertEqual(rc, 0, err)
            self.assertNotIn("level=warn", err)
            self.assertIn("Our Family: %d events added, 0 changed, %d as before." % (added, unchanged), out)
            with open(cal["file"]) as f:
                text = f.read()
            self.assertEqual(sorted(re.findall(r"SUMMARY:(.*)", text)), ["Book sale", "Game night", "Lantern walk", "Tree lighting"])

    def test_wrong_answers_are_explained_and_asked_again(self):
        with open(self.ics, "w") as f:
            f.write("mine")
        rc, out, _err = self.main(["setup"], [
            "", "New York", "America/New_Yrok", "Europe/Berlin", "", "not a site", "plain.example", "https://gone.example/",
            TEAM, TEAM, "", "3", "1", "~/family.ics", "~/nowhere/x.ics", "~/family.txt", "~/family2.ics", "yes"])
        self.assertEqual(rc, 0, out)
        for words in ("There is no time zone 'New York'. Did you mean America/New_York", "Did you mean America/New_York?",
                      "At least one is needed", "That is not the address of a website", "This site cannot be used: it has no calendar",
                      "towncal could not read it, see above", "status 404", "This one is in the calendar already",
                      "Write numbers from 1 to 2", "family.ics exists already and stays as it is",
                      "nowhere does not exist. Create it first", "not the name of an .ics file"):
            self.assertIn(words, out)
        cal, = self.config()["calendar"]
        self.assertEqual((cal["timezone"], cal["file"], len(cal["source"])), ("Europe/Berlin", self.home + "/family2.ics", 1))
        with open(self.ics) as f:
            self.assertEqual(f.read(), "mine")

    def test_giving_up_at_any_question_writes_nothing(self):
        full = ["Family", "", TEAM, "", "1", "", "yes"]
        for stop, want in ((EOFError(), 1), (KeyboardInterrupt(), 130)):
            for n in range(len(full)):
                rc, out, _err = self.main(["setup"], full[:n] + [stop])
                self.assertEqual((rc, self.files()), (want, []), (n, out))
                self.assertIn("Stopped, nothing was written.", out)
        rc, out, _err = self.main(["setup"], full[:-1] + ["no"])
        self.assertEqual((rc, self.files()), (1, []))

    def test_an_existing_config_stays_and_the_second_has_its_own_state(self):
        answers = ["Family", "", TEAM, "", "", "", ""]
        self.assertEqual(self.main(["setup"], answers)[0], 0)
        with open(self.conf) as f:
            before = f.read()
        second = self.home + "/second one.toml"
        rc, out, _err = self.main(["setup"], [self.conf, second] + answers[:5] + ["~/two.ics", ""])
        self.assertEqual(rc, 0, out)
        self.assertIn("There is a config already, it stays as it is: " + self.conf, out)
        self.assertIn("  towncal --config '%s' run --dry-run" % second, out)
        with open(self.conf) as f:
            self.assertEqual(f.read(), before)
        for argv in (["run"], ["--config", second, "run"]):       # the same calendar name, no shared state
            rc, out, err = self.main(argv)
            self.assertIn("Family: 1 event added", out, err)
        # a file that appears while the questions are asked is not overwritten either
        third = self.home + "/third.toml"

        def late(path):
            with open(third, "w") as f:
                f.write("x")
            return real(path)
        real = es.load_config
        with mock.patch.object(es, "load_config", late):
            rc, out, _err = self.main(["--config", third, "setup"], answers[:5] + ["~/three.ics", ""])
        self.assertEqual(rc, 1)
        self.assertIn("Nothing was written: ", out)
        with open(third) as f:
            self.assertEqual(f.read(), "x")

    def test_a_calendar_on_a_server(self):
        dav = Dav()
        rc, out, _err = self.main(["setup"], ["Exampleton Events", "", TEAM, "", "2", "http://dav.example.org", "http://127.0.0.1:5232",
                                              "", "towncal", "/x", "", "", ""])
        self.assertEqual(rc, 0, out)
        self.assertIn("sends the password unencrypted", out)
        self.assertIn("collection must look like /user/name/", out)
        self.assertNotIn(PASSWORD, out)
        cfg = self.config()
        self.assertEqual((cfg["global"]["caldav_url"], cfg["calendar"][0]["collection"]),
                         ("http://127.0.0.1:5232", "/towncal/exampleton-events/"))
        self.assertLess(out.index("cat > "), out.index("towncal provision"))
        with open(self.home + "/.config/towncal/caldav.pass", "w") as f:
            f.write(PASSWORD + "\n")
        os.chmod(f.name, 0o600)
        for argv, words in ((["provision"], "created"), (["run"], "1 event added"), (["run"], "0 events added, 0 changed, 1 as before")):
            rc, out, err = self.main(argv, dav=dav)
            self.assertEqual(rc, 0, err)
            self.assertIn(words, out)
        self.assertEqual(len(dav.items), 1)

    def test_text_that_would_break_the_config(self):
        rc, out, _err = self.main(["setup"], ['A "b" \\ ü\x7f', "", TEAM, "", "", "~/a.ics", ""])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.config()["calendar"][0]["display_name"], 'A "b" \\ ü\x7f')


if __name__ == "__main__":
    unittest.main()
