# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""What a run says at its end: the plain words on stdout, the level of the summary line and the exit code must
agree. No network.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import functools
import io
import os
import tempfile
import unittest
from unittest import mock

from test_ics_feed import FEED, feed, game
from test_towncal import Web, es

INIT = es.Fetcher.__init__
OTHER = "https://other.example.org/feed.ics?team=7&api_key=S3CRETkey&x=1"


def one_game(n, days=9):
    """A feed with n games from in nine days on."""
    day = es.dt.date.today() + es.dt.timedelta(days=days)
    return feed(*(game("g%d@example.org" % k, "Game %d" % k, (day + es.dt.timedelta(days=k)).strftime("%Y%m%dT180000Z"),
                       (day + es.dt.timedelta(days=k)).strftime("%Y%m%dT190000Z")) for k in range(n)))


class TestResults(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.pages = {FEED: one_game(2), OTHER: one_game(1, days=30)}

    def run_main(self, *argv, urls=(FEED,), more="", target='file = "%s/family.ics"'):
        """(exit code, stdout, stderr) of `towncal run` with an ics_feed for each url."""
        conf = os.path.join(self.dir, "c.toml")
        with open(conf, "w") as f:
            f.write('[global]\nstate_dir = "%s/state"\n[[calendar]]\nname = "family"\ndisplay_name = "Our Family"\n'
                    'timezone = "America/New_York"\n%s\n%s\n' % (self.dir, target.replace("%s", self.dir), more))
            for n, url in enumerate(urls, 1):
                f.write('[[calendar.source]]\nid = "s%d"\nname = "Team %d"\ntype = "ics_feed"\nfeed_url = "%s"\n' % (n, n, url))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                mock.patch.object(es.Fetcher, "_wait", lambda *a: None), \
                mock.patch.object(es.Fetcher, "__init__", functools.partialmethod(INIT, sleep=lambda s: None)):
            rc = es.main(["--config", conf, "run", *argv], transport=Web(self.pages), environ={})
        self.retry = "towncal --config %s run --calendar family" % conf
        return rc, out.getvalue(), err.getvalue()

    def summary(self, err):
        """(level, fields) of the one summary line."""
        line, = [x for x in err.splitlines() if " summary calendar=family " in x]
        return line.split("level=")[1].split()[0], dict(x.split("=") for x in line.split(" summary ")[1].split())

    def test_new_events_then_unchanged(self):
        rc, out, err = self.run_main()
        level, f = self.summary(err)
        self.assertEqual((rc, level, f["added"], f["sources_ok"]), (0, "ok", "2", "1"))
        self.assertIn("Our Family: 2 events added, 0 changed, 0 as before.\n  Calendar: %s/family.ics\n" % self.dir, out)
        rc, out, err = self.run_main()
        level, f = self.summary(err)
        self.assertEqual((rc, level, f["unchanged"]), (0, "ok", "2"))
        self.assertEqual(out, "Our Family: 0 events added, 0 changed, 2 as before.\n  Calendar: %s/family.ics\n" % self.dir)

    def test_partial_failure(self):
        self.pages[OTHER] = 503
        rc, out, err = self.run_main(urls=(FEED, OTHER))
        level, f = self.summary(err)
        self.assertEqual((rc, level, f["added"], f["sources_ok"], f["sources_failed"]), (1, "info", "2", "1", "1"))
        self.assertNotIn("level=ok", err)
        self.assertIn("Our Family: 2 events added", out)
        self.assertIn("Not read: Team 2 (the site answered 503: a fault of the site).", out)
        self.assertIn("The events of this source that are in the calendar stay as they are.", out)
        self.assertIn("To try again: %s after " % self.retry, out)

    def test_total_failure_of_a_single_source_and_the_pause_after_it(self):
        self.run_main()
        with open(self.dir + "/family.ics") as f:
            before = f.read()
        self.pages[FEED] = 404
        rc, out, err = self.run_main()
        level, f = self.summary(err)
        self.assertEqual((rc, level, f["sources_ok"], f["sources_failed"]), (1, "warn", "0", "1"))
        self.assertNotIn("level=ok", err)
        self.assertIn("Our Family: no source could be read, the calendar stays as it is.", out)
        self.assertIn("404: there is no such page, check the address", out)
        rc, out, err = self.run_main()
        level, f = self.summary(err)
        self.assertEqual((rc, level, f["sources_skipped"]), (0, "info", "1"))
        self.assertIn("Not asked: Team 1 failed before (the site answered 404", out)
        with open(self.dir + "/family.ics") as f:
            self.assertEqual(f.read(), before)
        self.pages[FEED] = one_game(2)
        rc, out, err = self.run_main("--force")         # the way back that the text names
        self.assertEqual((rc, self.summary(err)[0]), (0, "ok"), out)

    def test_total_failure_of_several_sources(self):
        self.pages = {FEED: OSError("no route"), OTHER: "<html>maintenance</html>"}
        rc, out, err = self.run_main(urls=(FEED, OTHER))
        self.assertEqual((rc, self.summary(err)[0]), (1, "warn"))
        self.assertIn("The events of these sources that are", out)
        self.assertEqual(out.count("Not read:"), 2)

    def test_no_key_of_an_address_anywhere(self):
        for answer in (503, 404, "<html>x</html>", OSError("refused " + OTHER)):
            self.pages[OTHER] = answer
            rc, out, err = self.run_main("--force", urls=(OTHER,))
            self.assertEqual(rc, 1)
            with open(self.dir + "/state/state.json") as f:
                saved = f.read()
            for text in (out, err, saved):
                self.assertNotIn("S3CRETkey", text)
        self.assertEqual(es.hide_private("https://me:pw@a.example/x?token=abc&team=7 end"), "https://...@a.example/x?token=...&team=7 end")

    def test_dry_run_and_its_failure(self):
        rc, out, err = self.run_main("--dry-run")
        self.assertEqual((rc, self.summary(err)[0]), (0, "ok"))
        self.assertIn("Our Family: dry run, nothing written: 2 events would be added, 0 changed, 0 as before.", out)
        self.pages[FEED] = 500
        rc, out, err = self.run_main("--dry-run")
        self.assertEqual((rc, self.summary(err)[0]), (1, "warn"))
        self.assertIn("To try again: %s --dry-run\n" % self.retry, out)

    def test_over_the_limit(self):
        rc, out, err = self.run_main(more="max_initial_import = 1")
        self.assertEqual(rc, 1)
        self.assertIn("level=warn too_many_changes", err)
        self.assertIn("nothing was written, 2 changes at once are more than the limit of 1", out)
        self.assertIn(self.retry + " --force", out)

    def test_calendar_that_cannot_be_written(self):
        rc, out, err = self.run_main(target='file = "%s/none/family.ics"')
        self.assertEqual(rc, 2)
        self.assertIn("level=crit calendar_file", err)
        self.assertIn("Our Family: the calendar cannot be read or written, nothing was changed.\n  Why: the folder ", out)
        swap = os.replace

        def no_calendar(tmp, path):
            """The folder of the calendar file takes no new file."""
            if str(path).endswith("family.ics"):
                raise PermissionError(13, "Permission denied")
            swap(tmp, path)
        with mock.patch.object(es.os, "replace", no_calendar):
            rc, out, err = self.run_main()
        level, f = self.summary(err)
        self.assertEqual((rc, level, f["added"], f["write_errors"]), (1, "warn", "0", "1"))
        self.assertIn("Our Family: 0 events added", out)
        self.assertIn("Not written: cannot write %s/family.ics: Permission denied" % self.dir, out)


if __name__ == "__main__":
    unittest.main()
