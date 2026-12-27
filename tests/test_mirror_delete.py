#!/usr/bin/env python3
"""Tests for the opt-in mirror_delete setting, past_days and adopt_any_file_name. One test per
delete guard. Same fakes as test_towncal.

Run:  python -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import tempfile
import unittest

from test_towncal import COLL, Env, es
from test_ics_feed import FEED, feed, game, old_item, source, unfold, vevent

FEED2 = "https://feeds.example.org/team2/schedule.ics"
A = ("esd-game-1@example.org", "GAME - A at B", "20261210T020000Z", "20261210T033000Z")
B = ("esd-game-2@example.org", "GAME - C at A", "20261212T020000Z", "20261212T033000Z")
C = ("esd-game-3@example.org", "GAME - A at D", "20261215T020000Z", "20261215T033000Z")
PAST = ("esd-game-0@example.org", "GAME - A at E", "20261201T020000Z", "20261201T033000Z")


def two_sources(**over):
    s1 = source(keep_uids=True, keep_alarms=True)[0]
    s2 = dict(s1, id="team2", name="Team 2", feed_url=FEED2)
    s1.update(over)
    s2.update(over)
    return [s1, s2]


def menv(mirror=True, f1=(A, B), f2=(C,), **cal_over):
    cal_over.setdefault("source", two_sources())
    if mirror:
        cal_over.setdefault("mirror_delete", True)
    e = Env({FEED: feed(*(game(*g) for g in f1)), FEED2: feed(*(game(*g) for g in f2))}, **cal_over)
    return e


def run(e, **kw):
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc, c = e.run(**kw)
    e.err = err.getvalue()
    return rc, c


def deletes(e):
    return [p for m, p in e.dav.log if m == "DELETE"]


class TestPartialRead(unittest.TestCase):
    def test_a_read_at_the_event_limit_deletes_nothing(self):
        url = "https://x.example/events"

        def page(*names):
            return "<html>%s</html>" % "".join('<script type="application/ld+json">%s</script>' % json.dumps(
                {"@type": "Event", "name": n, "startDate": "2026-12-%02dT19:00:00" % (20 + "abcd".index(n)),
                 "url": url + "/" + n}) for n in names)

        e = Env({url: page("a", "b", "c")}, mirror_delete=True, source=[
            {"id": "s", "name": "S", "type": "jsonld_page", "page_url": url, "max_events_per_page": 3}])
        self.assertEqual(run(e)[1]["added"], 3)
        e.web.pages[url] = page("d", "a", "b", "c")          # "c" is now behind the limit
        c = run(e)[1]
        self.assertEqual((c["deleted"], len(e.dav.items), deletes(e)), (0, 4, []))
        self.assertIn("page or event limit", repr(e.lines))


class TestMirrorDelete(unittest.TestCase):
    def setUp(self):
        self.maxDiff = None

    def test_default_never_deletes(self):
        e = menv(mirror=False)
        run(e)
        e.web.pages[FEED] = feed(game(*A))
        rc, c = run(e)
        self.assertEqual((rc, c["missing"], c["deleted"], len(e.dav.items)), (0, 1, 0, 3))
        self.assertEqual(deletes(e), [])
        self.assertNotIn("mirror_delete", e.err)

    def test_mirror_deletes_what_left_every_source(self):
        e = menv()
        rc, c = run(e)
        self.assertEqual((rc, c["added"]), (0, 3))
        self.assertIn("WARNING: calendar exampleton-events has mirror_delete = true", e.err)
        self.assertTrue(any(t.startswith("mirror_delete calendar=exampleton-events on") for t in e.levels("info")))
        e.web.pages[FEED] = feed(game(*A))
        rc, c = run(e)
        self.assertEqual((rc, c["deleted"], c["missing"]), (0, 1, 0))
        self.assertEqual(deletes(e), [COLL + B[0] + ".ics"])
        self.assertEqual(sorted(e.dav.items), sorted(COLL + g[0] + ".ics" for g in (A, C)))
        self.assertTrue(any(t.startswith("delete calendar=exampleton-events uid=%s" % B[0]) for t in e.levels("info")))
        self.assertIn("deleted=1", e.levels("ok")[-1])
        self.assertIn("DELETE 2026-12-11 GAME - C at A", e.out)
        rc, c = run(e)                                     # settled: nothing more to do
        self.assertEqual((c["deleted"], c["unchanged"]), (0, 2))

    def test_dry_run_lists_the_deletes(self):
        e = menv()
        run(e)
        e.web.pages[FEED] = feed(game(*A))
        before = dict(e.dav.items)
        rc, c = run(e, dry_run=True)
        self.assertEqual((rc, c["deleted"]), (0, 1))
        self.assertIn("WOULD DELETE 2026-12-11 GAME - C at A %s" % B[0], e.out)
        self.assertEqual(e.dav.items, before)
        self.assertEqual(deletes(e), [])

    def held(self, e, rc_want=None):
        before = dict(e.dav.items)
        rc, c = run(e)
        if rc_want is not None:
            self.assertEqual(rc, rc_want, e.lines)
        self.assertEqual(c["deleted"], 0)
        self.assertEqual(deletes(e), [])
        self.assertEqual(set(e.dav.items), set(before))
        return c

    def test_guard_failed_source(self):
        e = menv()
        run(e)
        e.web.pages[FEED] = feed(game(*A))
        e.web.pages[FEED2] = "<html>maintenance</html>"
        c = self.held(e, rc_want=1)
        self.assertEqual(c["missing"], 1)                 # B; C's source is down, so C is not missing
        self.assertTrue(any("mirror_delete_held calendar=exampleton-events entries=2" in t and "1 sources failed" in t
                            for t in e.levels("info")), e.lines)

    def test_guard_skipped_source(self):
        e = menv()
        run(e)
        e.web.pages[FEED2] = 503
        run(e)                                             # team2 fails: back-off starts
        e.web.pages[FEED] = feed(game(*A))
        e.web.pages[FEED2] = feed(game(*C))
        before = dict(e.dav.items)
        rc, c = run(e, advance_h=0)                         # inside the back-off
        self.assertEqual((c["deleted"], deletes(e), set(e.dav.items)), (0, [], set(before)))
        self.assertEqual(c["sources_skipped"], 1)

    def test_guard_disabled_source(self):
        e = menv()
        run(e)
        e.cal["source"][1]["enabled"] = False
        e.web.pages[FEED] = feed(game(*A))
        self.held(e)
        self.assertTrue(any("source team2 disabled" in t for t in e.levels("info")))

    def test_guard_empty_source(self):
        e = menv(source=two_sources(allow_empty=True))
        run(e)
        e.web.pages[FEED] = feed(game(*A))
        e.web.pages[FEED2] = feed()
        self.held(e)
        self.assertTrue(any("source team2 empty" in t for t in e.levels("info")))

    def test_guard_parse_errors(self):
        e = menv()
        run(e)
        e.web.pages[FEED] = feed(game(*A), vevent("", "no uid", "20261220T190000Z"))
        self.held(e)
        self.assertTrue(any("parse errors" in t for t in e.levels("info")))

    def test_guard_suspicious_drop(self):
        many = [("g%d@x" % i, "GAME %d" % i, "202612%02dT020000Z" % (10 + i), "202612%02dT033000Z" % (10 + i))
                for i in range(10)]
        e = menv(f1=many, max_changes_per_run=60)
        run(e)
        e.web.pages[FEED] = feed(game(*many[0]), game(*many[1]))
        self.held(e)
        self.assertTrue(e.levels("warn") and "source_suspicious" in e.levels("warn")[0])

    def dropped(self, was, now):
        many = [("g%d@x" % i, "GAME %d" % i, "202612%02dT020000Z" % (10 + i % 20), "202612%02dT033000Z" % (10 + i % 20))
                for i in range(was)]
        e = menv(f1=many, f2=(("g-other@x", "OTHER", "20270110T020000Z", "20270110T033000Z"),), max_changes_per_run=60)
        run(e, force=True)
        e.web.pages[FEED] = feed(*(game(*g) for g in many[:now]))
        return e, many

    def test_drop_is_held_for_every_run_of_three_days(self):
        e, _ = self.dropped(10, 2)
        for n in range(12):                                     # 12 runs, 6 h apart = 2 days 18 h
            self.held(e)
            self.assertTrue(any("mirror_delete_held" in t and "entries=8" in t and "dropped from 10 to 2" in t
                                for t in e.levels("info")), (n, e.lines))
            self.assertEqual(sum("source_suspicious" in t for t in e.levels("warn")), 1 if n == 0 else 0)
        rc, c = run(e)                                          # 3 days after the first: it is real
        self.assertEqual((c["deleted"], len(e.dav.items)), (8, 3))
        self.assertTrue(any("source_drop_accepted" in t and "lasted 3 days" in t for t in e.levels("warn")))
        rc, c = run(e)
        self.assertEqual((c["deleted"], c["unchanged"]), (0, 3))
        self.assertFalse(any("source_suspicious" in t for _l, t in e.lines))

    def test_drop_is_accepted_with_force(self):
        e, _ = self.dropped(10, 2)
        self.held(e)
        rc, c = run(e, dry_run=True, force=True)
        self.assertEqual((c["deleted"], len(e.dav.items)), (8, 11))
        self.held(e)                                            # the dry run accepted nothing
        rc, c = run(e, force=True)
        self.assertEqual((c["deleted"], len(e.dav.items)), (8, 3))

    def test_a_recovered_source_starts_over(self):
        e, many = self.dropped(10, 2)
        self.held(e)
        e.web.pages[FEED] = feed(*(game(*g) for g in many))
        run(e, advance_h=96)
        e.web.pages[FEED] = feed(game(*many[0]), game(*many[1]))
        self.held(e)                                            # a new drop, not one of 4 days ago

    def test_a_failed_read_starts_over(self):
        e, many = self.dropped(10, 2)
        self.held(e)
        good = e.web.pages[FEED]
        e.web.pages[FEED] = "<html>maintenance</html>"
        run(e)
        e.web.pages[FEED] = good
        run(e, advance_h=96)
        self.assertEqual(len(e.dav.items), 11)

    def test_guard_offline(self):
        e = menv()
        run(e)
        e.web.pages[FEED] = feed(game(*A))
        import types
        orig = e.run

        def offline_run(dry_run=False, force=False, advance_h=6):
            real = types.SimpleNamespace
            try:
                types.SimpleNamespace = lambda **kw: real(offline=True, **kw)
                return orig(dry_run, force, advance_h)
            finally:
                types.SimpleNamespace = real
        e.run = offline_run
        self.held(e)
        self.assertTrue(any("mirror_delete_held" in t and "offline" in t for t in e.levels("info")))

    def test_guard_only_own_entries(self):
        e = menv(f1=(A, B, PAST), adopt_feed_uids=True)
        manual = old_item("manual-1", "My own note", "20261212T150000Z", "20261212T160000Z")
        e.dav.items[COLL + "manual-1.ics"] = ('"m1"', manual)
        past = old_item(*PAST)
        e.dav.items[COLL + PAST[0] + ".ics"] = ('"p"', past)
        run(e)
        e.web.pages[FEED] = feed(game(*A))                # B and PAST leave the feed
        rc, c = run(e)
        self.assertEqual(deletes(e), [COLL + B[0] + ".ics"])   # the manual item and history stay
        self.assertEqual(e.dav.items[COLL + "manual-1.ics"], ('"m1"', manual))
        self.assertEqual(e.dav.items[COLL + PAST[0] + ".ics"], ('"p"', past))

    def test_guard_change_limit(self):
        e = menv(max_changes_per_run=1)
        run(e, force=True)
        e.web.pages[FEED] = feed(game("esd-game-9@example.org", "GAME - F at A", "20261220T020000Z",
                                      "20261220T033000Z"))   # A and B gone, one new: 1 add + 2 deletes > 1
        rc, c = run(e)
        self.assertEqual(rc, 1)
        self.assertEqual(deletes(e), [])
        self.assertEqual(len(e.dav.items), 3)
        self.assertTrue(any("too_many_changes" in t and "planned=3" in t for t in e.levels("warn")), e.lines)
        rc, c = run(e, dry_run=True)
        self.assertEqual(e.out.count("WOULD DELETE"), 2)    # the blocked plan is still shown in a dry run

    def test_delete_needs_the_current_etag(self):
        e = menv()
        run(e)
        e.web.pages[FEED] = feed(game(*A))
        real = e.client.delete
        href = COLL + B[0] + ".ics"

        def racing(h, etag):
            e.dav.items[h] = ('"changed"', e.dav.items[h][1])   # changed by someone in between
            return real(h, etag)
        e.client.delete = racing
        rc, c = run(e)
        self.assertEqual((c["deleted"], c["conflicts"]), (0, 1))
        self.assertIn(href, e.dav.items)

    def test_href_guard_for_deletes(self):
        with self.assertRaises(es.DavError):
            es.CalDAV("http://127.0.0.1:5232", "u", "p", transport=lambda *a: (204, {}, b"")).delete(COLL + "x.ics", "")


class TestPastDays(unittest.TestCase):
    def test_score_reaches_a_played_game(self):
        e = menv(mirror=False, f1=(PAST, A), f2=(C,), past_days=30)
        run(e)
        self.assertIn(COLL + PAST[0] + ".ics", e.dav.items)
        e.web.pages[FEED] = feed(game(PAST[0], "GAME - A (3) at E (2)", PAST[2], PAST[3]), game(*A))
        rc, c = run(e)
        self.assertEqual((rc, c["updated"], c["frozen"]), (0, 1, 0))
        self.assertIn("SUMMARY:GAME - A (3) at E (2)", unfold(e.dav.items[COLL + PAST[0] + ".ics"][1]))

    def test_without_past_days_history_is_frozen(self):
        e = menv(mirror=False, f1=(PAST, A), f2=(C,))
        run(e)
        self.assertNotIn(COLL + PAST[0] + ".ics", e.dav.items)

    def test_outside_the_window_is_frozen_and_never_deleted(self):
        e = menv(f1=(PAST, A), past_days=30)
        run(e)
        e.today = e.today.replace(year=2027, month=2)      # PAST is now older than 30 days
        e.web.pages[FEED] = feed(game(*A))
        rc, c = run(e)
        self.assertIn(COLL + PAST[0] + ".ics", e.dav.items)
        self.assertNotIn(COLL + PAST[0] + ".ics", deletes(e))


class TestAdoptAnyFileName(unittest.TestCase):
    def seeded(self, **over):
        e = menv(mirror=False, adopt_feed_uids=True, **over)
        e.dav.items[COLL + "02D62B60-9A74-4820-A5B928FD25399D70.ics"] = ('"o"', old_item(*A))
        return e

    def test_refused_without_the_option(self):
        e = self.seeded()
        rc, c = run(e)
        self.assertEqual(c["adopted"], 0)
        self.assertEqual(e.dav.items[COLL + "02D62B60-9A74-4820-A5B928FD25399D70.ics"], ('"o"', old_item(*A)))
        self.assertNotIn(COLL + A[0] + ".ics", e.dav.items)  # and no twin made

    def test_adopted_in_place_under_its_own_name(self):
        e = self.seeded(adopt_any_file_name=True)
        rc, c = run(e)
        self.assertEqual((rc, c["adopted"], c["updated"], c["added"]), (0, 1, 1, 2))
        h = COLL + "02D62B60-9A74-4820-A5B928FD25399D70.ics"
        self.assertNotIn(COLL + A[0] + ".ics", e.dav.items)
        t = unfold(e.dav.items[h][1])
        self.assertIn("UID:%s\r\n" % A[0], t)
        self.assertIn("X-EVENT-SYNC-KEYS:team:", t)
        rc, c = run(e)
        self.assertEqual((c["adopted"], c["updated"], c["unchanged"]), (0, 0, 3))
        e.web.pages[FEED] = feed(game(A[0], "GAME - A (1) at B (0)", A[2], A[3]), game(*B))
        rc, c = run(e)
        self.assertEqual(c["updated"], 1)
        self.assertIn("SUMMARY:GAME - A (1) at B (0)", unfold(e.dav.items[h][1]))

    def test_takeover_counts_as_the_first_import(self):
        e = self.seeded(adopt_any_file_name=True, max_changes_per_run=1, max_initial_import=5)
        rc, c = run(e)                                     # 1 adopted update + 2 adds > 1, but <= 5
        self.assertEqual((rc, c["adopted"], c["updated"], c["added"]), (0, 1, 1, 2))

    def test_mirror_can_delete_an_adopted_item(self):
        e = self.seeded(adopt_any_file_name=True, mirror_delete=True)
        run(e)
        run(e)
        e.web.pages[FEED] = feed(game(*B))
        rc, c = run(e)
        self.assertEqual(deletes(e), [COLL + "02D62B60-9A74-4820-A5B928FD25399D70.ics"])

    def test_guard_href(self):
        g = es.guard_href
        self.assertEqual(g(COLL, COLL + "X-1.ics", "esd-game-1@x", any_name=True), COLL + "X-1.ics")
        for bad in (COLL + "sub/X.ics", "/towncal/other/X.ics", COLL + ".hidden.ics", COLL + "X.txt"):
            with self.assertRaises(ValueError):
                g(COLL, bad, "esd-game-1@x", any_name=True)
        with self.assertRaises(ValueError):
            g(COLL, COLL + "X-1.ics", "esd-game-1@x")          # without the option
        with self.assertRaises(ValueError):
            g(COLL, COLL + "X-1.ics", None, any_name=True)     # only for a kept feed UID


class TestConfig(unittest.TestCase):
    def load(self, extra):
        import os
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = os.path.join(d.name, "c.toml")
        with open(p, "w") as f:
            f.write('[global]\ncaldav_url = "https://cal.example.org"\ncaldav_user = "u"\npassword_file = "x"\n'
                    'state_dir = "x"\nuser_agent = "t"\n[[calendar]]\nname = "c"\ncollection = "/u/c/"\n'
                    'display_name = "C"\ntimezone = "America/New_York"\n' + extra + '\n[[calendar.source]]\nid = "s"\ntype = "ics_feed"\n'
                    'feed_url = "https://feeds.example.org/a.ics"\n')
        return es.load_config(p)

    def test_options(self):
        c = self.load("mirror_delete = true\npast_days = 1500\nadopt_feed_uids = true\nadopt_any_file_name = true")
        self.assertIs(c["calendar"][0]["mirror_delete"], True)
        for bad in ('mirror_delete = "yes"', "past_days = -1", "past_days = 9999", "past_days = true",
                    "adopt_any_file_name = true"):
            with self.assertRaises(ValueError, msg=bad):
                self.load(bad)


class TestOwnFiles(unittest.TestCase):
    def test_item_with_an_impossible_date_is_read(self):
        for val in ("DTSTART;VALUE=DATE:20261332", "DTSTART:20260231T120000"):
            ics = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:x\r\n%s\r\nSUMMARY:t\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n" % val
            ex = es.parse_existing(COLL + "x.ics", '"1"', ics)
            self.assertEqual((ex.day, ex.start, ex.uid), (None, None, "x"))

    def test_state_is_not_written_through_a_link(self):
        with tempfile.TemporaryDirectory() as d:
            other = os.path.join(d, "other")
            with open(other, "w") as f:
                f.write("keep")
            state = es.State(os.path.join(d, "state.json"))
            os.symlink(other, state.path + ".tmp")
            state.save()
            with open(other) as f:
                self.assertEqual(f.read(), "keep")
            self.assertFalse(os.path.islink(state.path))


if __name__ == "__main__":
    unittest.main()
