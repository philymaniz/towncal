# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""What a run prints on a terminal, where a person reads it, and in a file or a pipe, where a program does, with
and without --verbose. No network.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import functools
import io
import logging
import os
import re
import tempfile
import unittest
from unittest import mock

from test_ics_feed import FEED, feed, game
from test_results import INIT, OTHER, one_game
from test_towncal import COLL, PASSWORD, Dav, Web, es, sitemap


READING = "towncal: reading the sources of Our Family. This can take minutes when a site asks for pauses\n"


class Terminal(io.StringIO):
    """A stderr that is a terminal."""

    def isatty(self):
        """Yes."""
        return True


class Records(logging.Handler):
    """Stands for syslog."""

    def __init__(self):
        """Nothing so far."""
        super().__init__()
        self.lines = []

    def emit(self, record):
        """Keep the line."""
        self.lines.append(record.getMessage())


def levels(err):
    """The levels of the log lines in a stderr."""
    return set(re.findall(r"(?m)^towncal: level=(\w+) ", err))


def steady(text):
    """A text without the one number that differs from run to run."""
    return re.sub(r"duration_s=\S+", "duration_s=0", text)


class TestTerminal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        with open(self.dir + "/pass", "w", encoding="utf-8") as f:
            f.write(PASSWORD + "\n")
        os.chmod(self.dir + "/pass", 0o600)
        self.pages, self.dav, self.syslog = {FEED: one_game(2), OTHER: one_game(1, days=30)}, Dav(), Records()

    def main(self, *argv, terminal=True, urls=(FEED,), more="", server=False):
        """(exit code, stdout, stderr) of one call."""
        conf = self.dir + "/c.toml"
        with open(conf, "w", encoding="utf-8") as f:
            f.write('[global]\nstate_dir = "%s/state"\ncaldav_url = "http://127.0.0.1:5232"\ncaldav_user = "towncal"\n'
                    'password_file = "%s/pass"\n[[calendar]]\nname = "family"\ndisplay_name = "Our Family"\n'
                    'timezone = "America/New_York"\n%s\n%s\n' % (
                        self.dir, self.dir, 'collection = "%s"' % COLL if server else 'file = "%s/family.ics"' % self.dir, more))
            for n, url in enumerate(urls, 1):
                f.write('[[calendar.source]]\nid = "s%d"\nname = "Team %d"\ntype = "ics_feed"\nfeed_url = "%s"\n' % (n, n, url))
        out, err = io.StringIO(), Terminal() if terminal else io.StringIO()
        self.syslog.lines = []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                mock.patch.object(es.Fetcher, "_wait", lambda *a: None), \
                mock.patch.object(es.Fetcher, "__init__", functools.partialmethod(INIT, sleep=lambda s: None)):
            rc = es.main(["--config", conf, *argv], transport=Web(self.pages), dav_transport=self.dav, environ={},
                         log_handlers=[self.syslog])
        return rc, out.getvalue(), err.getvalue()

    def test_a_good_run_on_a_terminal_is_only_the_changes_and_the_result(self):
        rc, out, err = self.main("run")
        self.assertEqual((rc, err), (0, READING))
        self.assertEqual(out.count("\nADD ") + out.startswith("ADD "), 2)
        self.assertTrue(out.endswith("Our Family: 2 events added, 0 changed, 0 as before.\n  Calendar: %s/family.ics\n" % self.dir), out)

    def test_verbose_brings_the_lines_back(self):
        rc, out, err = self.main("run", "--verbose")
        self.assertEqual((rc, levels(err)), (0, {"info", "ok"}))
        self.assertIn("towncal: level=info source calendar=family source=s1 status=ok items=2 kept=2\n", err)
        self.assertIn("towncal: level=ok summary calendar=family ", err)
        self.assertIn("2 events added", out)

    def test_a_file_or_a_pipe_gets_every_line_with_and_without_verbose(self):
        plain = self.main("run", "--dry-run", terminal=False)
        self.assertEqual(levels(plain[2]), {"info", "ok"})
        self.assertNotIn("listed", plain[1])
        self.assertEqual([steady(str(x)) for x in self.main("run", "--dry-run", "--verbose", terminal=False)], [steady(str(x)) for x in plain])
        shown = self.main("run", "--dry-run", "--verbose")
        self.assertEqual(steady(shown[2]), steady(plain[2]))

    def test_syslog_gets_every_line(self):
        self.main("run", terminal=False)
        os.unlink(self.dir + "/family.ics")
        want = [steady(x) for x in self.syslog.lines]
        self.assertEqual({x.split()[0] for x in want}, {"level=info", "level=ok"})
        self.assertEqual(self.main("run")[2], READING)
        self.assertEqual([steady(x) for x in self.syslog.lines], want)

    def test_warnings_and_errors_are_always_there(self):
        rc, _out, err = self.main("run", more="max_initial_import = 1\nno_such_key = 1")
        self.assertEqual((rc, levels(err)), (1, {"warn"}))
        self.assertIn("too_many_changes", err)
        self.assertIn("config_unknown_key", err)
        self.pages[FEED] = 404
        self.assertEqual(levels(self.main("run")[2]), {"warn"})
        os.unlink(self.dir + "/pass")
        rc, _out, err = self.main("run", server=True)
        self.assertEqual((rc, levels(err)), (2, {"crit"}))

    def test_a_dry_run_says_what_each_source_lists(self):
        self.pages[OTHER] = feed(game("x@example.org", "Long ago", "20200101T180000Z", "20200101T190000Z"))
        for argv in ((), ("--verbose",)):
            rc, out, err = self.main("run", "--dry-run", *argv, urls=(FEED, OTHER))
            self.assertEqual((rc, err == READING), (0, not argv))
            self.assertIn("  Calendar: %s/family.ics\n  source s1: 2 events listed, 2 taken\n  source s2: 1 event listed, 0 taken\n"
                          % self.dir, out)
        self.assertNotIn("listed", self.main("run", urls=(FEED, OTHER))[1])

    def test_a_dry_run_over_the_limit_or_with_a_failed_source(self):
        self.pages[OTHER] = 503
        out = self.main("run", "--dry-run", urls=(FEED, OTHER), more="max_initial_import = 1")[1]
        self.assertIn("  source s1: 2 events listed, 2 taken\n", out)
        self.assertNotIn("source s2", out)
        self.assertIn("Not read: Team 2 (the site answered 503", out)

    def test_status_and_a_dry_run_have_the_same_words(self):
        self.main("run")
        said = re.search(r"source s1: (.*)\n", self.main("run", "--dry-run")[1])[1]
        self.assertRegex(self.main("status")[1], r"(?m)^  source s1: last read \S+ \S+ \S+, %s$" % re.escape(said))

    def test_a_page_that_is_gone_is_not_listed_in_a_dry_run_nor_in_status(self):
        site = "https://venue.example.org"
        pages = ["%s/event/%d" % (site, n) for n in range(4)]
        self.pages = {site + "/sitemap.xml": sitemap([(x, es.dt.date.today().isoformat()) for x in pages])}
        for n, url in enumerate(pages):
            day = (es.dt.date.today() + es.dt.timedelta(days=5 + n)).isoformat()
            self.pages[url] = '<script type="application/ld+json">%s</script>' % es.json.dumps(
                {"@type": "Event", "name": "Concert %d" % n, "startDate": day + "T19:00:00", "url": url})
        source = {"urls": (), "more": '[[calendar.source]]\nid = "s1"\nname = "Venue"\ntype = "jsonld_sitemap"\n'
                                      'sitemap_url = "%s/sitemap.xml"\n' % site}
        self.pages[pages[3]] = 404
        said = re.search(r"source s1: (.*)\n", self.main("run", "--dry-run", **source)[1])[1]
        self.assertEqual(said, "3 events listed, 3 taken")
        self.assertIn(" items=4 kept=3\n", self.main("run", terminal=False, **source)[2])
        self.assertRegex(self.main("status", **source)[1], r"(?m)^  source s1: last read \S+ \S+ \S+, %s$" % re.escape(said))

    def test_the_end_of_a_dry_run(self):
        plain = "This was a dry run. It does not change what towncal status shows.\n"
        counters = "dry run: nothing written, source health not updated; requests=\\d+ not_modified=0 cache=\\d+\n"
        for urls in ((FEED,), ()):
            out = self.main("run", "--dry-run", urls=urls)[1]
            self.assertTrue(out.endswith("\n" + plain), out)
            self.assertNotIn("requests=", out)
        self.assertNotIn("This was a dry run", self.main("run")[1])
        for argv, terminal in (((), False), (("--verbose",), False), (("--verbose",), True)):
            out = self.main("run", "--dry-run", *argv, terminal=terminal)[1]
            self.assertRegex(out, "\n" + counters + r"\Z")
            self.assertNotIn(plain, out)

    def test_what_a_hidden_line_said_and_the_result_does_not(self):
        out = self.main("run", urls=())[1]
        self.assertIn("The config has no [[calendar.source]] below this calendar, so nothing is read.\n", out)
        self.assertNotIn("has no [[", self.main("run", urls=(), terminal=False)[1])
        out = self.main("run", "--dry-run", server=True)[1]
        self.assertIn('This calendar is not on the server yet, "towncal provision" creates it.\n', out)

    def test_the_line_about_the_reading_is_there_before_the_first_source(self):
        seen = []
        with mock.patch.dict(es.ADAPTERS, {"ics_feed": lambda src, ctx: seen.append(es.sys.stderr.getvalue()) or []}):
            self.main("run", urls=(FEED, OTHER))
        self.assertEqual(seen, [READING] * 2)

    def test_the_line_about_the_reading_only_where_somebody_waits(self):
        more = '[[calendar]]\nname = "empty"\ndisplay_name = "Empty"\ntimezone = "America/New_York"\nfile = "%s/e.ics"\n' % self.dir
        self.assertEqual(self.main("run", more='[[calendar.source]]\nid = "a"\nname = "A"\ntype = "ics_feed"\nfeed_url = "%s"\n%s'
                                   % (OTHER, more), urls=())[2], READING)
        for kw in ({"terminal": False}, {"urls": ()}):
            self.assertNotIn("reading the sources", self.main("run", **kw)[2])
        for argv in (("--verbose",), ("--offline",)):
            self.assertNotIn("reading the sources", self.main("run", *argv)[2])
        self.pages[FEED] = 503
        err = self.main("run")[2]
        self.assertTrue(err.startswith(READING + "towncal: level=warn summary "), err)
        out, err = self.main("run")[1:]      # the source waits after its failure, so nothing is read
        self.assertIn("Not asked: Team 1", out)
        self.assertEqual(err, "")

    def test_why_a_mirror_calendar_keeps_entries(self):
        mirror = {"more": "mirror_delete = true"}
        self.main("run", **mirror)
        self.pages[FEED], self.pages[OTHER] = one_game(1), 503
        rc, out, _err = self.main("run", urls=(FEED, OTHER), **mirror)
        self.assertEqual(rc, 1)
        self.assertIn("\n  Listed by no source in this run: 1 entry. It stays for now, because not every source was read.\n", out)
        self.assertNotIn("Listed by no source", self.main("run", urls=(FEED, OTHER), terminal=False, **mirror)[1])
        out = self.main("run", "--offline", **mirror)[1]
        self.assertIn("It stays for now, because --offline reads only old copies.", out)
        out = self.main("run", **mirror)[1]
        self.assertIn("1 deleted", out)
        self.assertNotIn("Listed by no source", out)

    def test_the_entries_of_a_failed_source_are_not_called_listed_by_no_source(self):
        mirror = {"more": "mirror_delete = true", "urls": (FEED, OTHER)}
        self.main("run", **mirror)
        self.pages[OTHER] = 503
        out = self.main("run", **mirror)[1]
        self.assertIn("The events of this source that are in the calendar stay as they are.", out)
        self.assertNotIn("Listed by no source", out)
        os.unlink(self.dir + "/state/state.json")        # the source is asked again, not skipped
        err = self.main("run", terminal=False, **mirror)[2]
        self.assertIn("level=info mirror_delete_held calendar=family entries=1 (no source that was read lists them, but this "
                      "run may not delete: ", err)

    def test_a_mirror_calendar_after_a_failed_write(self):
        mirror = {"more": "mirror_delete = true", "server": True}
        self.main("provision", **mirror)
        self.main("run", **mirror)
        self.pages[FEED] = one_game(1, days=90)
        with mock.patch.object(es.CalDAV, "put", side_effect=es.DavError("status 507")):
            out = self.main("run", **mirror)[1]
        self.assertIn("\n  Listed by no source in this run: 1 entry. It stays for now, because not every write went through.\n", out)

    def test_a_second_run_at_the_same_time(self):
        self.main("run")
        with es.run_lock(os.path.join(self.dir, "state", es.LOCK_NAME)):
            rc, out, err = self.main("run")
            self.assertEqual((rc, out), (0, ""))
            self.assertEqual(err, "towncal: another run is not finished yet, so this one did nothing. Try again later\n")
            for more in ({"terminal": False}, {}):
                err = self.main("run", *([] if more else ["--verbose"]), **more)[2]
                self.assertEqual((levels(err), err.count("\n")), ({"info"}, 1))

    def test_provision(self):
        rc, out, err = self.main("provision", "--dry-run", server=True)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("provision family: ", out)
        self.assertEqual(levels(self.main("provision", "--dry-run", server=True, terminal=False)[2]), {"info"})
        self.assertIn("level=info provision calendar=family action=create", self.main("provision", "--verbose", server=True)[2])
        self.dav.password = "another"
        self.assertEqual(levels(self.main("provision", server=True)[2]), {"crit"})


class TestHeldText(unittest.TestCase):
    def test_words(self):
        for n, reasons, want in ((1, "", "1 entry. It stays for now."),
                                 (2, "", "2 entries. They stay for now."),
                                 (1, "a", "1 entry. It stays for now, because a."),
                                 (2, "ab", "2 entries. They stay for now, because a and b."),
                                 (2, "abc", "2 entries. They stay for now, because a, b, and c."),
                                 (2, "abcde", "2 entries. They stay for now, because a, b, and 3 more reasons.")):
            self.assertEqual(es.held_text(n, list(reasons)), "Listed by no source in this run: " + want)


class TestSourceState(unittest.TestCase):
    def test_words(self):
        read = {"last_ok": "2027-01-01T04:49:01Z", "last_seen": 88, "last_kept": 44, "failures": 0, "last_error": ""}
        bad = {"failures": 3, "last_error": "status 503 for https://a.example/x?key=1"}
        reason = "(the site answered 503: a fault of the site)"
        for state, want in (
                (read, "last read T, 88 events listed, 44 taken"),
                ({**read, "last_seen": 1, "last_kept": 1}, "last read T, 1 event listed, 1 taken"),
                ({**read, "last_seen": 3}, "last read T, 3 events listed, 44 taken (every date of a series counts)"),
                ({**read, **bad}, "last read T, 88 events listed, 44 taken, 3 failed tries since then " + reason),
                ({**bad, "failures": 1}, "not read yet, 1 failed try " + reason),
                ({}, "not read yet"),
                ({**read, "last_kept": 2, "drop_since": 5}, "last read T, far fewer events listed than the usual 88, 2 taken"),
                ({"last_ok": "x", "last_kept": 2, "drop_since": 5}, "last read T, far fewer events listed than usual, 2 taken"),
                ({"last_ok": "x", "last_kept": 1}, "last read T, 1 event taken")):
            with self.subTest(want=want), mock.patch.object(es, "local_time", lambda t: "T"):
                self.assertEqual(es.source_state_text(state), want)


if __name__ == "__main__":
    unittest.main()
