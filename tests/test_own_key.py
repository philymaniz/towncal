# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the parts that act for the user personally: the source type nps_events, which needs the
user's own API key, and the ics_feed setting robots_disallow_ok. No network: a fake transport serves
answers in the shape of the real API, filled with made-up parks, places and events.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

from test_ics_feed import FEED, Web503, env, feed, source, vevent
from test_meetings import fetch, load_source
from test_towncal import BASE, es

KEY = "Made-Up-Key-0123456789"
IDENT = "0A1B2C3D-0000-1111-2222333344445555"
API = "developer.nps.gov/api/v1/events"
ROBOTS = "User-agent: *\nCrawl-delay: 20\nDisallow: /\n"
SECRET = "0123456789abcdef0123456789abcdef"


def key_file(text=KEY + "\n", mode=0o600):
    """A file that holds an API key."""
    path = os.path.join(tempfile.mkdtemp(dir=BASE.name), "key")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, mode)
    return path


def slot(start, end, sun=False):
    """One entry of the times list."""
    return {"timestart": start, "timeend": end, "sunrisestart": str(sun).lower(), "sunsetend": str(sun).lower()}


def event(ident=IDENT, **over):
    """One event as the API sends it: booleans and numbers are text."""
    ev = {"id": ident, "title": "Lighthouse &amp; Harbor Walk", "isrecurring": "true", "isallday": "false", "isfree": "true",
          "isregresrequired": "false", "regresurl": "", "regresinfo": "", "infourl": "", "feeinfo": "", "timeinfo": "",
          "datestart": "2026-12-05", "dateend": "2027-03-31", "dates": ["2026-12-12", "2026-12-19"],
          "times": [slot("10:00 AM", "11:30 AM")], "cancelleddatelist": [], "types": ["Guided Tour"], "tags": ["lighthouse"],
          "location": "Visitor Center", "parkfullname": "Exampleton National Seashore", "description": "<p>Bring a <b>hat</b>.</p>",
          "contactname": "Pat Example", "contacttelephonenumber": "555-0100", "contactemailaddress": "pat@example.org"}
    ev.update(over)
    return ev


def answer(*events, total=None):
    """One page of the API."""
    return {"total": str(len(events) if total is None else total), "pagenumber": "1", "pagesize": "50", "errors": [],
            "data": list(events)}


def nps(*events, pages=None, src=None, **kw):
    """Run the adapter; returns (occs, ctx, calls)."""
    src = {"type": "nps_events", "park_codes": ["exam"], "api_key_file": key_file(), **(src or {})}
    return fetch(src, pages or [(API, answer(*events))], **kw)


class TestNpsEvents(unittest.TestCase):
    def test_one_entry_per_day(self):
        occs, ctx, _calls = nps(event())
        self.assertEqual([o.key for o in occs], ["src:%s@20261212" % IDENT, "src:%s@20261219" % IDENT])
        o = occs[0]
        self.assertEqual((o.title, o.start.isoformat(), o.end.isoformat()),
                         ("Lighthouse & Harbor Walk", "2026-12-12T10:00:00-05:00", "2026-12-12T11:30:00-05:00"))
        self.assertEqual((o.venue, o.address, o.organizer), ("Visitor Center",) + ("Exampleton National Seashore",) * 2)
        self.assertEqual((o.category, o.cost, o.registration, o.description, o.status),
                         ("Guided Tour", "Free", "", "Bring a hat.", "CONFIRMED"))
        self.assertEqual(o.source_url, "https://www.nps.gov/planyourvisit/event-details.htm?id=" + IDENT)
        self.assertEqual((ctx.items_seen, ctx.parse_errors), (1, 0))

    def test_the_contact_person_is_not_copied(self):
        text = repr(nps(event())[0])
        for private in ("Pat", "555-0100", "pat@example.org"):
            self.assertNotIn(private, text)

    def test_single_event_keeps_its_key_when_it_moves(self):
        one = dict(isrecurring="false", datestart="2026-12-12", dateend="2026-12-12", dates=["2026-12-12"])
        moved = dict(isrecurring="false", datestart="2026-12-13", dateend="2026-12-13", dates=["2026-12-13"])
        self.assertEqual([o.key for ev in (one, moved) for o in nps(event(**ev))[0]], ["src:" + IDENT] * 2)

    def test_several_times_a_day(self):
        occs, _ctx, _calls = nps(event(dates=["2026-12-12"], times=[
            slot("02:00 PM", "03:00 PM"), slot("10:00 AM", "11:00 AM"), slot("10:00 AM", "11:30 AM")]))
        self.assertEqual([(o.key[-14:], o.start.hour, o.end.strftime("%H:%M")) for o in occs],
                         [("45555@20261212", 10, "11:30"), ("@20261212-1400", 14, "15:00")])

    def test_days_without_a_clock_time(self):
        for over, notes in ((dict(isallday="true"), []), (dict(times=[]), ["Time not announced."]),
                            (dict(times=[slot("", "", sun=True)]), ["From sunrise to sunset."]),
                            (dict(times=[], timeinfo="After the <b>noon</b> talk"), ["Times: After the noon talk"])):
            o = nps(event(**over))[0][0]
            self.assertEqual((o.day, o.start, o.notes), (dt.date(2026, 12, 12), None, notes), over)

    def test_ends(self):
        for times, end in ((slot("09:00 PM", "12:30 AM"), "2026-12-13T00:30:00-05:00"), (slot("09:00 PM", "09:00 PM"), None),
                           (slot("09:00 PM", ""), None)):
            o = nps(event(times=[times]))[0][0]
            self.assertEqual(o.end and o.end.isoformat(), end)
        o = nps(event(times=[slot("09:00 PM", "11:00 PM"), slot("09:00 PM", "12:30 AM")]))[0][0]
        self.assertEqual(o.end.isoformat(), "2026-12-13T00:30:00-05:00")       # the longer one

    def test_a_cancelled_day(self):
        occs, _ctx, _calls = nps(event(cancelleddatelist=["11/28/2026", "12/19/2026"]))
        self.assertEqual([o.status for o in occs], ["CONFIRMED", "CANCELLED"])

    def test_cost_and_registration(self):
        o = nps(event(isfree="false", feeinfo="Adults $5", isregresrequired="true", regresinfo="Call the park",
                      regresurl="www.example.org/book", infourl="https://www.example.org/walk"))[0][0]
        self.assertEqual((o.cost, o.registration, o.registration_url, o.website),
                         ("Adults $5", "Call the park", "https://www.example.org/book", "https://www.example.org/walk"))
        o = nps(event(isregresrequired="true", location=""))[0][0]
        self.assertEqual((o.registration, o.venue, o.address), ("Required", "Exampleton National Seashore", ""))

    def test_only_the_asked_days(self):
        ev = event(dates=["2026-12-01", "2026-12-12", "2027-01-20", "2199-12-31"])
        self.assertEqual(len(nps(ev)[0]), 1)                                   # 30 days ahead
        self.assertEqual(len(nps(ev, src={"days_ahead": 60})[0]), 2)
        occs, ctx, _calls = nps(event(dates=[]))                               # a series that has ended
        self.assertEqual((occs, ctx.items_seen, ctx.parse_errors), ([], 1, 0))

    def test_filters_see_the_tags(self):
        self.assertEqual(len(nps(event(), filters={"only_category": ["lighthouse"]})[0]), 2)
        self.assertEqual(len(nps(event(), filters={"exclude_category": ["^Guided"]})[0]), 0)

    def test_pages(self):
        pages = [("pageNumber=1", answer(event("A-1"), total=4)), ("pageNumber=2", answer(event("A-1"), event("A-2"), total=4)),
                 ("pageNumber=3", answer(event("A-3"), total=4))]
        occs, ctx, calls = nps(pages=pages)
        self.assertEqual(({o.key.split("@")[0] for o in occs}, len(occs), len(calls)), ({"src:A-1", "src:A-2", "src:A-3"}, 6, 3))
        self.assertFalse(ctx.capped)
        self.assertIn("parkCode=exam&dateStart=2026-12-08&dateEnd=2027-01-07&pageSize=50&pageNumber=1", calls[0][0])
        _occs, ctx, calls = nps(pages=pages, src={"max_pages": 2})
        self.assertEqual((ctx.capped, len(calls)), (True, 2))

    def test_pages_smaller_than_asked(self):
        """The API may send fewer events a page than asked for (it does for more than 50)."""
        pages = [("pageNumber=%d" % n, answer(event("A-%d" % n), event("B-%d" % n), total=6)) for n in (1, 2, 3)]
        occs, ctx, calls = nps(pages=pages)
        self.assertEqual((len(occs), len(calls), ctx.capped), (12, 3, False))

    def test_bad_answers(self):
        for body in ([], {"error": "x"}, {"data": [], "total": None}):
            with self.assertRaisesRegex(es.SourceError, "API answer has no"):
                nps(pages=[(API, body)])
        occs, ctx, _calls = nps(event("../x"), event("A-1", dates=None), event("A-2", times=[slot("25:00 PM", "")]), "x", event())
        self.assertEqual((ctx.items_seen, ctx.parse_errors, len(occs)), (5, 3, 4))


class TestApiKey(unittest.TestCase):
    def test_sent_as_header_only(self):
        _occs, ctx, calls = nps(event())
        self.assertEqual(calls[0][1][es.API_KEY_HEADER], KEY)
        self.assertNotIn(KEY, calls[0][0] + repr(ctx.logs))

    def test_from_the_environment(self):
        with mock.patch.dict(os.environ, {"MY_NPS_KEY": KEY}):
            _occs, _ctx, calls = nps(event(), src={"api_key_file": "", "api_key_env": "MY_NPS_KEY"})
        self.assertEqual(calls[0][1][es.API_KEY_HEADER], KEY)

    def test_missing_or_open_to_others(self):
        for src, error in (({"api_key_file": "/nonexistent/key"}, "unreadable"), ({"api_key_file": key_file("\n")}, "is empty"),
                           ({"api_key_file": key_file(mode=0o644)}, "chmod 600"),
                           ({"api_key_file": "", "api_key_env": "TOWNCAL_NOT_SET"}, "named by api_key_env is not set")):
            with self.assertRaisesRegex(es.SourceError, error):
                nps(event(), src=src)

    def test_a_bad_key_is_not_shown(self):
        for bad in ("two words", "line\nbreak", "caf\u00e9"):
            with self.assertRaisesRegex(es.SourceError, "one word of plain characters") as e:
                nps(event(), src={"api_key_file": key_file(bad)})
            self.assertNotIn(bad, str(e.exception))

    def test_a_key_in_the_wrong_setting_is_not_shown(self):
        pasted = "a1B2" * 10                       # could be the name of a variable as well
        with self.assertRaises(es.SourceError) as e:
            nps(event(), src={"api_key_file": "", "api_key_env": pasted})
        self.assertNotIn(pasted, str(e.exception))
        for over, error in (({"api_key_file": pasted}, "full path"), ({"api_key_env": KEY}, "name of an environment variable")):
            with self.assertRaisesRegex(ValueError, error) as e:
                load_source({"type": "nps_events", "park_codes": ["exam"], **over})
            self.assertNotIn(str(*over.values()), str(e.exception))

    def test_only_this_source_fails(self):
        e = env(feed(vevent("a", "One", "20261210T190000")), source=source() + [
            {"id": "park", "name": "Park", "type": "nps_events", "park_codes": ["exam"], "api_key_file": "/nonexistent/key"}])
        rc, c = e.run()
        self.assertEqual((rc, c["sources_failed"], c["added"]), (1, 1, 1))

    def test_config(self):
        ok = {"type": "nps_events", "park_codes": ["exam", "tone"], "api_key_file": "~/nps.key"}
        cfg = load_source(ok)
        self.assertEqual(cfg["calendar"][0]["source"][0]["api_key_file"], os.path.expanduser("~/nps.key"))
        load_source({"type": "nps_events", "park_codes": ["exam"], "api_key_env": "MY_NPS_KEY"})
        for over, error in (({"park_codes": "exam"}, "four letters"), ({"park_codes": ["exam&x"]}, "four letters"),
                            ({"api_key_file": ""}, "must be a text"), ({"api_key_file": 5}, "must be a text")):
            with self.assertRaisesRegex(ValueError, error):
                load_source({**ok, **over})
        with self.assertRaisesRegex(ValueError, "needs api_key_file"):
            load_source({"type": "nps_events", "park_codes": ["exam"]})
        with self.assertRaisesRegex(ValueError, "api_key_file") as e:
            load_source({**ok, "api_key": KEY})
        self.assertNotIn(KEY, str(e.exception))


class TestRobotsDisallow(unittest.TestCase):
    BODY = feed(vevent("a", "One", "20261210T190000"))

    def run_with(self, robots=ROBOTS, **over):
        """One run against a host whose robots.txt refuses everything; returns (rc, counts, env)."""
        e = env(self.BODY, source=source(**over))
        e.web = Web503({over.get("feed_url", FEED): self.BODY}, robots=robots)
        return (*e.run(), e)

    def test_obeyed_by_default(self):
        for over in ({}, {"robots_disallow_ok": False}):
            rc, c, e = self.run_with(**over)
            self.assertEqual((rc, c["sources_failed"], len(e.dav.items), len(e.web.calls)), (1, 1, 0, 1))

    def test_read_when_the_user_says_so(self):
        rc, c, e = self.run_with(robots_disallow_ok=True)
        self.assertEqual((rc, c["added"]), (0, 1))
        self.assertTrue(e.web.calls[0][0].endswith("/robots.txt"))
        self.assertTrue([x for x in e.levels("info") if x.startswith("robots_disallow_ok source=team")])

    def test_the_pause_is_kept(self):
        slept = []
        fetcher = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "towncal/test", transport=Web503({FEED: self.BODY}, robots=ROBOTS),
                             sleep=slept.append, clock=lambda: 1000.0)
        fetcher.get(FEED, robots_disallow_ok=True)
        self.assertEqual(slept, [20])

    def test_a_robots_txt_that_fails_still_stops(self):
        rc, c, _e = self.run_with(robots=503, robots_disallow_ok=True)
        self.assertEqual((rc, c["sources_failed"]), (1, 1))

    def test_config(self):
        load_source({"type": "ics_feed", "feed_url": FEED, "robots_disallow_ok": True})
        for src in ({"type": "ics_feed", "feed_url": FEED, "robots_disallow_ok": "yes"},
                    {"type": "ics_feed", "feed_url": FEED, "robots_disallow_ok": 1},
                    {"type": "rss_feed", "feed_url": FEED, "robots_disallow_ok": True}):
            with self.assertRaisesRegex(ValueError, "for ics_feed only"):
                load_source(src)


class TestPrivateAddress(unittest.TestCase):
    URL = "https://calendar.example.org/calendar/ical/me%%40example.org/private-%s/basic.ics" % SECRET

    def test_not_written_into_entries(self):
        for over, link in (({}, ""), ({"site_url": "https://club.example.org/"}, "https://club.example.org/")):
            o, = fetch({"type": "ics_feed", "feed_url": self.URL, **over},
                       [("basic.ics", feed(vevent("a", "One", "20261210T190000")))])[0]
            self.assertEqual(o.source_url, link)
        o, = fetch({"type": "ics_feed", "feed_url": FEED}, [(FEED, feed(vevent("a", "One", "20261210T190000")))])[0]
        self.assertEqual(o.source_url, FEED)

    def test_not_in_the_log_or_the_state(self):
        for pages, robots, error in (({self.URL: 404}, "", "status 404"), ({}, ROBOTS, "robots.txt disallows")):
            e = env("", source=source(feed_url=self.URL))
            e.web = Web503(pages, robots=robots)
            self.assertEqual(e.run()[1]["sources_failed"], 1)
            said = json.dumps([e.lines, e.state.data])
            self.assertIn(error, said)
            self.assertIn("/private-.../basic.ics", said)
            self.assertNotIn(SECRET, said)

    def test_an_address_cut_in_the_middle(self):
        """The error about the run deadline shows the first 200 characters of an address."""
        for n in range(100, 170):
            url = "https://calendar.example.org/calendar/ical/%s/private-%s/basic.ics" % ("a" * n, SECRET)
            fetcher = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "towncal/test", transport=Web503({}, robots=""),
                                 deadline=1.0, clock=lambda: 2.0)
            with self.assertRaisesRegex(es.FetchError, "deadline") as e:
                fetcher.get(url)
            self.assertNotIn(SECRET[:4], es.hide_private(str(e.exception)), n)
        self.assertEqual(es.hide_private("/private-events/ and /private-cafe-music/"), "/private-events/ and /private-cafe-music/")


if __name__ == "__main__":
    unittest.main()
