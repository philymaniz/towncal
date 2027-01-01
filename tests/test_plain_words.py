# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""What towncal says about itself: the help, a call without a command, the time zone of discover, the status,
and errors in the config. No network.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import re
import tempfile
import time
import tomllib
import unittest
from unittest import mock

from test_towncal import ROOT, es

COMMANDS = ["run", "provision", "status", "discover", "setup", "schedule"]
CONF = """[global]
state_dir = "%s/state"
[[calendar]]
name = "family"
display_name = "Our Family"
timezone = "America/New_York"
file = "%s/family.ics"
"""
SOURCE = '[[calendar.source]]\nid = "s1"\nname = "Team 1"\ntype = "ics_feed"\nfeed_url = "https://feeds.example.org/a.ics"\n'
# as 0.8.0 wrote it
STATE = {"version": 1, "hosts": {}, "calendars": {"family": {
    "last_attempt": "2027-01-01T04:49:00Z", "last_success": "2027-01-01T04:49:02Z",
    "last_summary": {"added": 1, "adopted": 0, "cancelled": 0, "conflicts": 0, "deleted": 0, "discovered": 47, "duplicates": 0,
                     "duration_s": 1.2, "frozen": 3, "held": 0, "missing": 0, "parse_errors": 0, "sources_failed": 0,
                     "sources_ok": 1, "sources_skipped": 0, "unchanged": 41, "updated": 2, "write_errors": 0},
    "sources": {"s1": {"failures": 0, "last_error": "", "last_kept": 47, "last_ok": "2027-01-01T04:49:01Z", "last_seen": 50,
                       "next_try": 0}}}}}


def call(*argv, **more):
    """(exit code, stdout, stderr) of one call."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = es.main(list(argv), **more)
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def words(text):
    """A text on one line: the help breaks its lines at the width of the terminal."""
    return " ".join(text.split())


class TestHelp(unittest.TestCase):
    def test_no_command_lists_them_and_names_setup(self):
        rc, out, err = call(environ={})
        self.assertEqual((rc, out), (3, ""))
        self.assertEqual(re.findall(r"(?m)^  ([a-z]+) +\S", err), COMMANDS)
        self.assertRegex(err, r"(?m)^New here: .*towncal.* setup$")
        self.assertNotIn("required", err)

    def test_the_help_names_the_exit_code_of_a_wrong_command_line(self):
        self.assertIn("3 no command or a wrong one", call("--help")[1])
        for argv in (["nope"], ["run", "--nope"], ["discover"]):
            rc, _out, err = call(*argv)
            self.assertEqual(rc, 3, argv)
            self.assertIn("error: ", err)

    def test_each_command_says_what_it_does_from_one_source(self):
        texts = es.command_help()
        self.assertEqual(list(texts), COMMANDS)
        whole, listed = words(es.__doc__), words(call("--help")[1])
        for name, text in texts.items():
            self.assertIn(text, whole)
            self.assertIn("%s %s" % (name, text.split(". ")[0]), listed)
            rc, out, _err = call(name, "--help")
            self.assertEqual(rc, 0)
            self.assertIn(words(text[0].upper() + text[1:] + "."), words(out))

    def test_the_list_is_not_called_cmd(self):
        self.assertIn("COMMAND", call("--help")[1])
        self.assertNotRegex(call("--help")[1] + call("nope")[2], r"\bcmd\b")

    def test_a_calendar_can_be_a_file(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            about = tomllib.load(f)["project"]["description"]
        for text in (about, words(call("--help")[1])):
            self.assertIn("in your own calendar, on a CalDAV server or in a file", text)


class TestDiscoverZone(unittest.TestCase):
    def zone(self, system, *argv):
        """(the zone that discover works with, its output) on a computer with the time zone system."""
        seen = []

        def site(url, cache, args, *_more):
            """Take the zone down; nothing is found."""
            seen.append(args.timezone)
            _more[-1]["read"] = 1
            return iter(())
        with mock.patch.object(es, "system_timezone", lambda: system), mock.patch.object(es, "discover_site", site):
            _rc, out, _err = call("discover", "https://s.example/", *argv)
        tomllib.loads(out)
        return seen[0], out

    def test_the_zone_of_the_computer_is_taken_and_said(self):
        zone, out = self.zone("Europe/Berlin")
        self.assertEqual(zone, "Europe/Berlin")
        self.assertIn("# time zone: Europe/Berlin, as on this computer", out)

    def test_a_computer_that_does_not_name_its_zone(self):
        zone, out = self.zone("")
        self.assertEqual(zone, "UTC")
        self.assertIn("# time zone: UTC, because", out)

    def test_an_option_wins(self):
        zone, out = self.zone("Europe/Berlin", "--timezone", "America/Chicago")
        self.assertEqual(zone, "America/Chicago")
        self.assertNotIn("# time zone", out)


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def main(self, command, text=SOURCE, state=None):
        """(exit code, stdout, stderr) of a command with these sources and this state file."""
        conf = os.path.join(self.dir, "c.toml")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(CONF % (self.dir, self.dir) + text)
        if state is not None:
            os.makedirs(self.dir + "/state", exist_ok=True)
            with open(self.dir + "/state/state.json", "w", encoding="utf-8") as f:
                json.dump(state, f)
        return call("--config", conf, command, environ={})


class TestStatus(Folder):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"TZ": "America/New_York"})
        patch.start()
        time.tzset()
        self.addCleanup(time.tzset)          # runs after the next one: the last added is the first called
        self.addCleanup(patch.stop)

    def status(self, **changes):
        """The output for the state of 0.8.0 with these changes of its last counts."""
        state = json.loads(json.dumps(STATE))
        state["calendars"]["family"]["last_summary"].update(changes)
        rc, out, err = self.main("status", state=state)
        self.assertEqual((rc, err), (0, ""))
        with open(self.dir + "/state/state.json", encoding="utf-8") as f:
            self.assertEqual(json.load(f), state)
        return out

    def test_a_state_file_of_0_8_0(self):
        out = self.status()
        self.assertIn("  last attempt: 2026-12-31 23:49 EST\n  last success: 2026-12-31 23:49 EST\n"
                      "  last finished run: 1 event added, 2 changed, 44 as before\n"
                      "    in numbers: added=1 discovered=47 duration_s=1.2 frozen=3 sources_ok=1 unchanged=41 updated=2 "
                      "(the others are 0)\n", out)
        self.assertIn("  source s1: last read 2026-12-31 23:49 EST, 50 events listed, 47 taken\n", out)
        self.assertNotIn("{", out)
        self.assertNotIn("Z", out)

    def test_it_does_not_call_a_bad_run_good(self):
        self.assertIn("run: no source could be read, the calendar stays as it is\n", self.status(sources_ok=0, sources_failed=1))
        self.assertIn("44 as before; 1 source was not read\n", self.status(sources_failed=1))
        self.assertIn("44 as before; 2 sources were not read\n", self.status(sources_failed=1, sources_skipped=1))
        self.assertIn("as before; not everything could be written, the next run tries again\n", self.status(write_errors=1))

    def test_an_older_state_file_with_held_entries(self):
        """It has no number of its own for what was kept: "held" is what it knows."""
        self.assertIn("44 as before, 2 kept, source not reached; 1 source was not read\n",
                      self.status(held=2, sources_failed=1))

    def test_it_makes_no_folder_and_no_file(self):
        conf = os.path.join(self.dir, "c.toml")
        with open(conf, "w", encoding="utf-8") as f:
            f.write(CONF.replace("%s/state", "%s/not/there") % (self.dir, self.dir) + SOURCE)
        for argv in (["status"], ["status", "--json"], ["status", "--calendar", "family"]):
            rc, out, err = call("--config", conf, *argv, environ={})
            self.assertEqual((rc, err), (0, ""), argv)
            self.assertIn("family", out)
            self.assertEqual(os.listdir(self.dir), ["c.toml"], argv)

    def test_before_the_first_run(self):
        out = self.main("status")[1]
        self.assertIn("  last attempt: never\n  last success: never\n  last finished run: none\n", out)
        self.assertIn("  source s1: not read yet\n", out)

    def test_a_pause_of_a_site_has_a_zone(self):
        state = {**STATE, "hosts": {"feeds.example.org": {"blocked_until": 4070908800}}}
        self.assertIn("host feeds.example.org asked us to wait until 2098-12-31 19:00 EST\n", self.main("status", state=state)[1])

    def test_a_damaged_state_file(self):
        for bad in (5, [1], "x\x1b[2J", {"added": "x"}, {"added": 1e999}):
            state = {"calendars": {"family": {"last_attempt": bad, "last_success": "0001-01-01T00:00:00+14:00", "last_summary": bad,
                                              "sources": {"s1": {"last_ok": bad, "last_error": bad}}}}}
            rc, out, _err = self.main("status", state=state)
            self.assertEqual(rc, 0, bad)
            self.assertNotIn("\x1b", out)


class TestConfigErrors(Folder):
    def error(self, text):
        """What the one line of a config error says."""
        rc, _out, err = self.main("run", text)
        self.assertEqual((rc, err.count("\n")), (3, 1), err)
        self.assertNotIn("crashed", err)
        return err.split("error=[")[1]

    def test_ids(self):
        second = SOURCE.replace("a.ics", "b.ics")
        for text, said in (
                (SOURCE + second.replace('id = "s1"\n', ""), "calendar 'family': source number 2 (Team 1) needs an id"),
                (SOURCE.replace('"s1"', '"My Team"'), "calendar 'family': source 'My Team': an id is a text of small letters"),
                (SOURCE.replace('"s1"', "7"), "calendar 'family': source 7: an id is a text of small letters"),
                (SOURCE + second, "calendar 'family': source 's1': another source of this calendar has the same id")):
            self.assertIn(said, self.error(text))

    def test_types(self):
        for typ, said in (('"nhl"', "calendar 'family': source 's1' has the unknown type 'nhl'. Did you mean nhl_schedule?"),
                          ('"ics_fed"', "Did you mean ics_feed?"), ('"nhl-schedule"', "Did you mean nhl_schedule?"),
                          ('"feed"', "Did you mean ics_feed or json_feed or rss_feed?"), ("5", "unknown type 5"),
                          ('["ics_feed"]', "unknown type ['ics_feed']"), ('""', "needs a type")):
            self.assertIn(said, self.error(SOURCE.replace('"ics_feed"', typ)))

    def test_a_type_like_no_other_gets_the_whole_list(self):
        text = self.error(SOURCE.replace('"ics_feed"', '"%s"' % ("x" * 300)))
        self.assertIn("There is: %s]" % ", ".join(sorted(es.ADAPTERS)), text)

    def test_calendar_names(self):
        again = "[[calendar]]" + (CONF % (self.dir, self.dir)).split("[[calendar]]")[1]
        self.assertIn("calendar 'family': another calendar has the same name", self.error(SOURCE + again))
        self.assertIn("calendar 'The Family': a name is a text of small letters", self.error(
            SOURCE + again.replace('"family"', '"The Family"')))


if __name__ == "__main__":
    unittest.main()
