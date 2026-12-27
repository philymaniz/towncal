# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for a calendar in a file (`file` in place of `collection`). Same fakes as test_towncal; the
CalDAV run of the same sources is what the file is compared with."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
import unittest.mock

from test_towncal import HF, LIBFEED, ROOT, Dav, Env, Web, es, ld_page, lib_event
from test_ics_feed import FEED, feed, game, source, unfold, vevent

A = ("game-1@example.org", "GAME - A at B", "20261210T020000Z", "20261210T033000Z")
B = ("game-2@example.org", "GAME - C at A", "20261212T020000Z", "20261212T033000Z")


class FileEnv(Env):
    """The test world of test_towncal with a file in place of the CalDAV server."""

    def __init__(self, pages=None, **cal_over):
        super().__init__(pages, provisioned=False, **cal_over)
        del self.cal["collection"]
        self.path = self.cal["file"] = os.path.join(self.tmp.name, "town.ics")
        self.client = es.IcsFile(self.path, es.calendar_props(self.cal), self.cal["timezone"])

    def text(self):
        with open(self.path, "rb") as f:
            return f.read().decode()

    def events(self):
        return {re.search(r"\nUID:(\S+)", e)[1]: e for e in re.findall(r"(?s)BEGIN:VEVENT.*?\nEND:VEVENT", unfold(self.text()))}


def plain(event):
    """An event without its time stamps (the hash of a status-only change holds them too)."""
    return re.sub(r"(?m)^(DTSTAMP|CREATED|LAST-MODIFIED):.*\n|(?<=:status-)\w+", "", event)


def dav_events(env):
    out = {}
    for _href, (_etag, text) in env.dav.items.items():
        e = re.search(r"(?s)BEGIN:VEVENT.*?\nEND:VEVENT", unfold(text))[0]
        out[re.search(r"\nUID:(\S+)", e)[1]] = e
    return out


class TestSameSync(unittest.TestCase):
    def both(self, change=lambda env: None, **over):
        """Run CalDAV and file worlds through the same steps; after each their events and counts are the same."""
        envs = Env(**over), FileEnv(**over)
        steps = [lambda e: None, lambda e: None, change, lambda e: None]
        for n, step in enumerate(steps):
            got = []
            for e in envs:
                step(e)
                rc, c = e.run()
                got.append((rc, {k: v for k, v in c.items() if k != "duration_s"}))
            self.assertEqual(got[0], got[1], "step %d" % n)
            want = {u: plain(t) for u, t in dav_events(envs[0]).items()}
            self.assertEqual(want, {u: plain(t) for u, t in envs[1].events().items()}, "step %d" % n)
            self.assertTrue(want)
        return envs

    def test_town_with_merges_filters_a_change_and_a_cancellation(self):
        def change(e):
            e.web.pages[HF] = ld_page("Exampleton Holiday Festival", "2026-12-12T15:00:00-05:00", "2026-12-13T20:00:00-05:00",
                                      "3pm - 8pm", status="EventCancelled")
            e.web.pages[LIBFEED] = json.dumps([lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])

        _dav, f = self.both(change)
        self.assertIn("CANCELLED: Exampleton Holiday Festival", f.text())
        self.assertNotIn("Trustees", f.text())

    def test_status_only_change_while_another_source_is_down(self):
        def change(e):
            e.web.pages[HF] = ld_page("Exampleton Holiday Festival", "2026-12-12T15:00:00-05:00", "2026-12-13T20:00:00-05:00",
                                      "3pm - 8pm", status="EventCancelled")
            e.web.pages["TOWN-12-2026"] = 500

        _dav, f = self.both(change)
        self.assertIn("(from Exampleton Festivals", unfold(f.text()))

    def test_feed_with_alarms_kept_uids_and_mirror_delete(self):
        def change(e):
            e.web.pages[FEED] = feed(game(*A))

        _dav, f = self.both(change, pages={FEED: feed(game(*A), game(*B))}, mirror_delete=True, filters={},
                            source=source(keep_uids=True, keep_alarms=True))
        self.assertEqual(list(f.events()), [A[0]])
        self.assertIn("TRIGGER:-PT15M", f.text())


class TestFile(unittest.TestCase):
    def feed_env(self, *games, **over):
        over.setdefault("source", source())
        return FileEnv({FEED: feed(*(game(*g) for g in games))}, filters={}, **over)

    def test_the_file_is_one_valid_calendar(self):
        e = FileEnv()
        e.run()
        text = e.text()
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//towncal//"))
        self.assertTrue(text.endswith("\r\nEND:VCALENDAR\r\n"))
        self.assertEqual([text.count(x) for x in ("BEGIN:VCALENDAR", "BEGIN:VTIMEZONE", "BEGIN:VEVENT")], [1, 1, 3])
        self.assertNotRegex(text, r"[^\r]\n")
        self.assertLessEqual(max(len(x.encode()) for x in text.split("\r\n")), 75)
        self.assertIn("X-WR-CALNAME:Exampleton Events\r\n", text)
        self.assertEqual(len(es.ics_components(text)[0]), 3)
        starts = re.findall(r"BEGIN:VEVENT.*?DTSTART[^:]*:(\S+)", text, re.S)
        self.assertEqual(starts, sorted(starts))

    def test_no_write_when_nothing_changed(self):
        e = FileEnv()
        e.run()
        self.assertIn("WRITE %s (3 events)" % e.path, e.out)
        before, stat = e.text(), os.stat(e.path)
        _rc, c = e.run()
        self.assertEqual((c["unchanged"], e.text(), os.stat(e.path).st_ino, os.stat(e.path).st_mtime_ns),
                         (3, before, stat.st_ino, stat.st_mtime_ns))
        self.assertNotIn("WRITE", e.out)

    def test_dry_run_shows_the_changes_and_writes_nothing(self):
        e = FileEnv()
        rc, c = e.run(dry_run=True)
        self.assertEqual((rc, c["added"], os.path.exists(e.path)), (0, 3, False))
        self.assertEqual(e.out.count("WOULD ADD"), 3)
        self.assertIn("WOULD WRITE %s (3 events)" % e.path, e.out)
        e.run()
        e.run(dry_run=True)
        self.assertNotIn("WOULD", e.out)
        e.web.pages[LIBFEED] = json.dumps([lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
        before = e.text()
        e.run(dry_run=True)
        self.assertIn("WOULD UPDATE", e.out)
        self.assertIn("WOULD WRITE %s (3 events)" % e.path, e.out)
        self.assertEqual(e.text(), before)

    def test_a_new_name_is_written_although_no_event_changed(self):
        e = FileEnv()
        e.run()
        e.client.head = dict(e.client.head, displayname="Another, Name")
        e.run(dry_run=True)
        self.assertIn("WOULD WRITE", e.out)
        e.run()
        self.assertIn("X-WR-CALNAME:Another\\, Name\r\n", e.text())

    def test_failed_empty_and_shrunken_sources_keep_the_entries(self):
        games = [("game-%d@example.org" % i, "GAME %d" % i, "202612%02dT020000Z" % (10 + i), "202612%02dT030000Z" % (10 + i))
                 for i in range(8)]
        for mirror in (False, True):
            for answer in (500, feed(), "<html>closed</html>", feed(game(*games[0]))):
                e = self.feed_env(*games, mirror_delete=mirror)
                with contextlib.redirect_stderr(io.StringIO()):
                    e.run()
                    before = e.text()
                    self.assertEqual(before.count("BEGIN:VEVENT"), 8)
                    e.web.pages[FEED] = answer
                    e.run()
                self.assertEqual(e.text(), before, (mirror, answer))

    def test_no_file_from_a_first_run_that_found_nothing(self):
        e = self.feed_env()
        self.assertEqual(e.run()[0], 1)
        self.assertFalse(os.path.exists(e.path))

    def test_too_many_changes_writes_nothing(self):
        e = FileEnv(max_initial_import=2)
        self.assertEqual(e.run()[0], 1)
        self.assertFalse(os.path.exists(e.path))
        e.run(force=True)
        self.assertEqual(len(e.events()), 3)

    def test_a_file_that_is_not_ours_or_damaged_is_left_alone(self):
        e = FileEnv()
        e.run()
        good = e.text().encode()
        for bad in (feed(game(*A)).encode(), good[:-40], good[:len(good) // 2], b"notes", good.replace(b"Story", b"\xff\xfe")):
            with open(e.path, "wb") as f:
                f.write(bad)
            for dry in (True, False):
                self.assertEqual(e.run(dry_run=dry, force=True)[0], 2)
                self.assertIn("is left alone", repr(e.levels("crit")))
            with open(e.path, "rb") as f:
                self.assertEqual(f.read(), bad)
        with open(e.path, "wb"):                             # an empty file is a calendar without entries
            pass
        self.assertEqual(e.run()[0], 0)
        self.assertEqual(len(e.events()), 3)

    def test_an_event_added_by_hand_stays(self):
        e = FileEnv()
        e.run()
        own = vevent("mine@example.net", "Dinner", 'DTSTART;TZID="My Zone":20261224T190000')
        zone = "BEGIN:VTIMEZONE\r\nTZID:My Zone\r\nBEGIN:STANDARD\r\nTZOFFSETFROM:+0100\r\nTZOFFSETTO:+0100\r\n" \
               "DTSTART:19700101T000000\r\nEND:STANDARD\r\nEND:VTIMEZONE"
        text = e.text().replace("END:VCALENDAR", zone + "\r\n" + own + "\r\nEND:VCALENDAR")
        with open(e.path, "wb") as f:
            f.write(text.encode())
        e.web.pages[LIBFEED] = json.dumps([lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
        _rc, c = e.run()
        self.assertEqual(c["updated"], 1)
        self.assertIn(own, e.text())
        self.assertIn(zone, e.text())
        self.assertIn("unmanaged_items", repr(e.lines))

    def test_source_text_cannot_end_an_event(self):
        e = self.feed_env()
        e.web.pages[FEED] = feed(vevent("x@example.org", "Fair", "20261212T020000Z", "20261212T033000Z", [
            "DESCRIPTION:one\\nEND:VEVENT\\nEND:VCALENDAR\\nBEGIN:VEVENT\\n" + "x" * 50 + "\\r\\nEND:VEVENT\\nlast"]))
        e.run()
        e.run()
        self.assertEqual(len(e.events()), 1)
        self.assertIn("last", unfold(e.text()))
        self.assertEqual(len(es.ics_components(e.text())[0]), 1)

    def test_past_entries_stay_and_their_zone_too(self):
        e = self.feed_env(A, B)
        e.run()
        e.cal["timezone"] = e.client.tzid = "America/Chicago"
        e.today = es.dt.date(2026, 12, 11)
        e.web.pages[FEED] = feed(game(*B))
        e.run()
        self.assertEqual(len(e.events()), 2)
        self.assertEqual(sorted(re.findall(r"\nTZID:(\S+)", e.text())), ["America/Chicago", "America/New_York"])

    def test_the_write_is_one_step_and_keeps_the_rights(self):
        e = FileEnv()
        old = os.umask(0o027)
        try:
            e.run()
        finally:
            os.umask(old)
        self.assertEqual(os.stat(e.path).st_mode & 0o777, 0o640)
        os.chmod(e.path, 0o604)
        before = e.text()
        e.web.pages[LIBFEED] = json.dumps([lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
        files = sorted(os.listdir(e.tmp.name))
        with unittest.mock.patch.object(es.os, "fsync", side_effect=OSError(28, "No space left on device")):
            rc, c = e.run()
        self.assertEqual((rc, c["updated"], c["write_errors"], e.text()), (1, 0, 1, before))
        self.assertIn("No space left", repr(e.levels("warn")))
        self.assertEqual(sorted(os.listdir(e.tmp.name)), files)      # no half file left
        self.assertEqual(e.run()[1]["updated"], 1)
        self.assertEqual(os.stat(e.path).st_mode & 0o777, 0o604)

    def test_a_symbolic_link_stays_one(self):
        e = FileEnv()
        os.mkdir(e.tmp.name + "/www")
        os.symlink("www/real.ics", e.path)
        e.client = es.IcsFile(e.path, es.calendar_props(e.cal), "America/New_York")
        e.run()
        self.assertTrue(os.path.islink(e.path))
        self.assertTrue(os.path.isfile(e.tmp.name + "/www/real.ics"))

    def test_a_change_from_elsewhere_during_the_run_is_not_overwritten(self):
        e = FileEnv()
        read, seen = es.IcsFile._read, []

        def changed(self):
            seen.append(1)
            if len(seen) == 2:
                with open(self.path, "wb") as f:
                    f.write(b"other")
            return read(self)

        with unittest.mock.patch.object(es.IcsFile, "_read", changed):
            rc, c = e.run()
        self.assertEqual((rc, c["added"], c["conflicts"], e.text()), (0, 0, 3, "other"))

    def test_missing_folder(self):
        e = FileEnv()
        e.client.path = e.tmp.name + "/none/town.ics"
        self.assertEqual(e.run(dry_run=True)[0], 2)
        self.assertIn("/none does not exist: create it", repr(e.levels("crit")))


class TestConfigAndCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def main(self, *argv, target='file = "%s/town.ics"', glob="", more="", dav=None):
        with open(self.dir + "/c.toml", "w") as f:
            f.write('[global]\nstate_dir = "%s/state"\n%s\n[[calendar]]\nname = "town"\ndisplay_name = "Town"\ntimezone = '
                    '"America/New_York"\n%s\n[[calendar.source]]\nid = "team"\ntype = "ics_feed"\nfeed_url = "%s"\n%s\n' % (
                        self.dir, glob, target.replace("%s", self.dir), FEED, more.replace("%s", self.dir)))
        day = es.dt.date.today() + es.dt.timedelta(days=9)
        web = Web({FEED: feed(game("g@example.org", "GAME", day.strftime("%Y%m%dT180000Z"), day.strftime("%Y%m%dT190000Z")))})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                unittest.mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                unittest.mock.patch.object(es.Fetcher, "_wait", lambda *a: None):
            rc = es.main(["--config", self.dir + "/c.toml", *argv], transport=web, dav_transport=dav, environ={})
        return rc, out.getvalue(), err.getvalue()

    def test_needs_no_server_no_password_and_no_provision(self):
        rc, out, err = self.main("run")
        self.assertEqual((rc, out.count("ADD ")), (0, 1), err)
        with open(self.dir + "/town.ics") as f:
            self.assertIn("SUMMARY:GAME", f.read())
        rc, out, err = self.main("provision")
        self.assertEqual(rc, 0, err)
        self.assertIn("nothing to do", out)
        rc, out, err = self.main("status")
        self.assertIn("calendar town (%s/town.ics)" % self.dir, out)
        self.assertNotIn("caldav", out)

    def test_exactly_one_target(self):
        for target, words in (("", "has neither"), ('collection = "/u/town/"\nfile = "%s/town.ics"', "not both")):
            rc, _out, err = self.main("run", target=target, glob='caldav_url = "http://127.0.0.1:5232"\ncaldav_user = "u"')
            self.assertEqual(rc, 3)
            self.assertIn("calendar 'town' needs either collection", err)
            self.assertIn(words, err)
        rc, _out, err = self.main("run", target='collection = "/u/town/"')
        self.assertEqual(rc, 3)
        self.assertIn("needs caldav_url (or give the calendar a file", err)

    def test_file_names_that_cannot_be(self):
        second = '[[calendar]]\nname = "two"\ndisplay_name = "Two"\ntimezone = "UTC"\nfile = "%s/./town.ics"'
        for target, more, words in (('file = "town.ics"', "", "full path"), ('file = "%s/town.txt"', "", ".ics file"),
                                    ("file = 5", "", ".ics file"), ('file = "%s/town.ics"', second, "same file"),
                                    ('file = "%s/town.ics"\nadopt_feed_uids = true', "", "for a collection")):
            rc, _out, err = self.main("run", target=target, more=more)
            self.assertEqual(rc, 3, target)
            self.assertIn(words, err)

    def test_missing_password_stops_only_the_calendars_on_the_server(self):
        two = '[[calendar]]\nname = "two"\ndisplay_name = "Two"\ntimezone = "UTC"\ncollection = "/u/two/"'
        glob = 'caldav_url = "http://127.0.0.1:5232"\ncaldav_user = "u"'
        rc, _out, err = self.main("run", glob=glob, more=two, dav=Dav())
        self.assertEqual(rc, 2)
        self.assertIn("password_unavailable", err)
        self.assertTrue(os.path.exists(self.dir + "/town.ics"))
        rc, _out, err = self.main("run", "--calendar", "town", glob=glob, more=two, dav=Dav())
        self.assertEqual(rc, 0, err)

    def test_the_example_config_loads_with_a_file(self):
        with open(os.path.join(ROOT, "towncal.example.toml"), encoding="utf-8") as f:
            text = f.read()
        text = re.sub(r'(?m)^collection = .*$', 'file = "~/exampleton.ics"', text)
        text = re.sub(r"(?m)^(caldav_\w+|password_file) = .*$", "", text)
        with open(self.dir + "/e.toml", "w", encoding="utf-8") as f:
            f.write(text)
        self.assertEqual(es.load_config(self.dir + "/e.toml")["calendar"][0]["file"], os.path.expanduser("~/exampleton.ics"))


if __name__ == "__main__":
    unittest.main()
