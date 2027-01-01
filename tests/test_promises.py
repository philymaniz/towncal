# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Promises of the README and docs/ that no other test held: each of these fails when the line that keeps the
promise is broken (found by breaking the lines one at a time).

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock

import test_community as community
from test_calendar_file import FileEnv
from test_community import communico, localist
from test_general import rss
from test_ics_feed import FEED, feed, game, source, unfold, vevent
from test_meetings import clerk, fetch
from test_towncal import (BASE, LIBFEED, TODAY, TZ, Capture, Clock, Env, Web, cp_li, cp_page, es, ld_page, lib_event,
                          sitemap, tribe_event)

T = dt.datetime
SITE = "https://events.example.org/"


def times(occs):
    """(title, day, start, end) of entries as short text."""
    return [(o.title, str(o.day), o.start and o.start.strftime("%H:%M"), o.end and o.end.strftime("%H:%M")) for o in occs]


class TestFetching(unittest.TestCase):
    def fetcher(self, *answers, **kw):
        """A fetcher whose site gives these answers in turn (the last one for ever)."""
        self.asked, self.slept, self.clock = [], [], Clock()
        answers = list(answers)

        def site(url, headers, timeout):
            if url.endswith("/robots.txt") and not kw.get("robots"):
                return 404, {}, b""
            self.asked.append(dict(headers))
            return answers.pop(0) if len(answers) > 1 else answers[0]

        return es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "town/1", transport=site, sleep=self.slept.append, clock=self.clock)

    def test_a_page_that_did_not_change_is_not_sent_again(self):
        f = self.fetcher((200, {"etag": '"1"', "last-modified": "Tue, 01 Dec 2026 10:00:00 GMT"}, b"hello"), (304, {}, b""))
        self.assertEqual([f.get("https://x.test/p") for _n in range(3)], ["hello"] * 3)
        self.assertNotIn("If-None-Match", self.asked[0])
        for headers in self.asked[1:]:
            self.assertEqual((headers["If-None-Match"], headers["If-Modified-Since"]), ('"1"', "Tue, 01 Dec 2026 10:00:00 GMT"))
        self.assertEqual(f.stats, {"requests": 4, "not_modified": 2, "cache_hits": 0})
        # "not modified" also makes the copy fresh again
        self.clock.t += 3000
        f.get("https://x.test/p")
        self.clock.t += 3000
        n = len(self.asked)
        self.assertEqual(f.get("https://x.test/p", max_age=3600), "hello")
        self.assertEqual(len(self.asked), n)

    def test_a_5xx_is_tried_three_times(self):
        f = self.fetcher((500, {}, b""), (502, {}, b""), (200, {}, b"hello"))
        self.assertEqual(f.get("https://x.test/p"), "hello")
        self.assertEqual(len(self.asked), 3)
        f = self.fetcher((500, {}, b""))
        with self.assertRaisesRegex(es.FetchError, "status 500"):
            f.get("https://x.test/p")
        self.assertEqual(len(self.asked), 3)

    def test_the_site_says_how_long_to_wait(self):
        for value, seconds in (("5", 600), ("7200", 7200), (None, 3600), ("soon", 3600), ("99999999", 7 * 86400)):
            f = self.fetcher((429, {"retry-after": value} if value else {}, b""), (200, {}, b"hello"))
            with self.assertRaises(es.FetchError):
                f.get("https://x.test/p")
            self.assertEqual(f.hosts["x.test"]["blocked_until"] - self.clock.t, seconds, value)
            self.clock.t += seconds - 1
            with self.assertRaisesRegex(es.FetchError, "asked us to wait"):
                f.get("https://x.test/other")
            self.clock.t += 2
            self.assertEqual(f.get("https://x.test/p"), "hello")
        now = T(2026, 12, 8, 12, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(es.retry_after("Tue, 08 Dec 2026 14:00:00 GMT", now), 7200)
        self.assertEqual(es.retry_after("Tue, 01 Dec 2026 14:00:00 GMT", now), 0)
        self.assertEqual(es.retry_after("Tue, 08 Jun 2027 14:00:00 GMT", now), 7 * 86400)

    def test_robots_txt_that_asks_to_wait_is_no_permission(self):
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "town/1", sleep=lambda s: None, clock=Clock(),
                       transport=lambda url, h, t: (429, {}, b"") if url.endswith("robots.txt") else (200, {}, b"page"))
        with self.assertRaisesRegex(es.FetchError, "robots.txt of x.test unavailable"):
            f.get("https://x.test/p")

    def test_two_requests_to_one_site_are_apart(self):
        f = self.fetcher((200, {}, b"a"))
        f.min_delay = 3
        for host in ("x.test", "x.test", "y.test"):
            f.get("https://%s/%d" % (host, len(self.asked)))
        self.assertEqual(self.slept, [3, 3, 3])          # the robots.txt of each counts as a request too

    def test_when_a_failing_source_warns(self):
        e = Env({}, source=source())
        warned = []
        for n in range(1, 13):
            e.run(advance_h=25)
            warned += [n] if any("source_failed" in t for t in e.levels("warn")) else []
        self.assertEqual(warned, [4, 8, 12])
        wait = e.state.cal("exampleton-events")["sources"]["team"]["next_try"] - e.clock()
        self.assertEqual(round(wait / 3600), 24)
        e = Env({}, source=source())
        waits = []
        for _n in range(6):
            e.run(advance_h=25)
            waits.append(round((e.state.cal("exampleton-events")["sources"]["team"]["next_try"] - e.clock()) / 3600))
        self.assertEqual(waits, [1, 2, 4, 8, 16, 24])


class TestCivicPlus(unittest.TestCase):
    SRC = {"type": "civicplus_calendar", "base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0,
           "detail_pages": False}

    def read(self, *rows, **over):
        return fetch({**self.SRC, **over}, [("month=12", cp_page({25: [cp_li(*r) for r in rows]}))])

    def test_an_event_that_ends_after_midnight(self):
        occs, _c, _calls = self.read((1, "Dance", "December 12, 2026, 8:00 PM - 1:00 AM"))
        self.assertEqual((len(occs), occs[0].start, occs[0].end), (1, T(2026, 12, 12, 20, tzinfo=TZ), T(2026, 12, 13, 1, tzinfo=TZ)))

    def test_a_series_has_a_key_for_each_date(self):
        rows = [(7, "Yoga", "December %d, 2026, 9:00 AM - 10:00 AM" % d) for d in (10, 17, 24)]
        occs, _c, _calls = self.read((8, "Fair", "December 11, 2026, 9:00 AM"), *rows)
        self.assertEqual([o.key for o in occs], ["src:8", "src:7@2026-12-10", "src:7@2026-12-17", "src:7@2026-12-24"])

    def test_all_days(self):
        occs, _c, _calls = self.read((1, "Sale", "December 12, 2026, All Day"), (2, "Fair", "December 18, 2026 - December 20, 2026"))
        self.assertEqual(times(occs), [("Sale", "2026-12-12", None, None)] + [("Fair", "2026-12-%d" % d, None, None) for d in (18, 19, 20)])
        self.assertEqual([o.key for o in occs[1:]], ["src:2#0", "src:2#1", "src:2#2"])

    def test_months_ahead(self):
        for months, want in ((0, ["month=12&year=2026"]), (2, ["month=12&year=2026", "month=1&year=2027", "month=2&year=2027"])):
            _o, _c, calls = fetch({**self.SRC, "months_ahead": months}, [("view=list", cp_page({25: []}))])
            self.assertEqual([c[0].split("view=list&")[1] for c in calls], want)


class TestJsonLd(unittest.TestCase):
    def read(self, *events, src=None, **kw):
        """One sitemap page with these events."""
        return fetch({"type": "jsonld_sitemap", "sitemap_url": SITE + "sitemap.xml", **(src or {})},
                     [("sitemap.xml", sitemap([(SITE + "e/1", str(dt.date.today()))])),
                      ("e/1", "".join('<script type="application/ld+json">%s</script>' % json.dumps(
                          {"@type": "Event", "url": SITE + "x/%d" % n, **ev}) for n, ev in enumerate(events)))], **kw)

    def test_the_offset_counts(self):
        occs, _c, _calls = self.read({"name": "Match", "startDate": "2026-12-10T19:00:00-08:00", "endDate": "2026-12-10T20:00:00-08:00"},
                                     {"name": "Call", "startDate": "2026-12-10T19:00:00Z"},
                                     {"name": "Local", "startDate": "2026-12-10T19:00:00"})
        self.assertEqual(times(occs), [("Match", "2026-12-10", "22:00", "23:00"), ("Call", "2026-12-10", "14:00", None),
                                       ("Local", "2026-12-10", "19:00", None)])

    def test_rescheduled_is_said(self):
        occs, _c, _calls = self.read({"name": "Fair", "startDate": "2026-12-10", "eventStatus": "https://schema.org/EventRescheduled"})
        self.assertIn("The organizer marked this event as rescheduled.", occs[0].notes)

    def test_old_pages_are_not_read(self):
        old = str(dt.date.today() - dt.timedelta(days=500))
        pages = [("sitemap.xml", sitemap([(SITE + "e/old", old), (SITE + "e/new", str(dt.date.today()))])),
                 ("e/", ld_page("Fair", "2026-12-10T19:00:00", None))]
        src = {"type": "jsonld_sitemap", "sitemap_url": SITE + "sitemap.xml"}
        self.assertEqual([c[0] for c in fetch(src, pages)[2]], [SITE + "sitemap.xml", SITE + "e/new"])
        self.assertEqual(len(fetch({**src, "skip_lastmod_older_than_days": 600}, pages)[2]), 3)

    def test_a_page_without_event_data_is_an_unreadable_item(self):
        _o, ctx, _calls = fetch({"type": "jsonld_sitemap", "sitemap_url": SITE + "sitemap.xml"},
                                [("sitemap.xml", sitemap([(SITE + "e/1", ""), (SITE + "e/2", "")])),
                                 ("e/1", ld_page("Fair", "2026-12-10T19:00:00", None)), ("e/2", "<html>login</html>")])
        self.assertEqual((ctx.items_seen, ctx.parse_errors), (2, 1))


class TestTribe(unittest.TestCase):
    SRC = {"type": "tribe_events", "base_url": "https://chamber.example.com"}

    def read(self, *events, src=None, **more):
        return fetch({**self.SRC, **(src or {})}, [("tribe/events", {"events": list(events), "next_rest_url": None, **more})])

    def test_whose_clock(self):
        ev = tribe_event(1, "Mixer", "2026-12-10 19:00:00", "2026-12-10 20:00:00")
        ev.update(utc_start_date="2026-12-11 01:30:00", utc_end_date="2026-12-11 02:30:00")
        self.assertEqual(times(self.read(ev)[0]), [("Mixer", "2026-12-10", "19:00", "20:00")])
        self.assertEqual(times(self.read(ev, src={"times_are_local": False})[0]), [("Mixer", "2026-12-10", "20:30", "21:30")])

    def test_all_day(self):
        occs = self.read(tribe_event(1, "Sale", "2026-12-10 00:00:00", "2026-12-10 23:59:59", all_day=True),
                         tribe_event(2, "Fair", "2026-12-12 00:00:00", "2026-12-13 23:59:59", all_day=True))[0]
        self.assertEqual(times(occs), [(t, d, None, None) for t, d in (("Sale", "2026-12-10"), ("Fair", "2026-12-12"), ("Fair", "2026-12-13"))])

    def test_pages(self):
        first = tribe_event(1, "One", "2026-12-10 19:00:00", "2026-12-10 20:00:00")
        second = tribe_event(2, "Two", "2026-12-11 19:00:00", "2026-12-11 20:00:00")
        nxt = "https://chamber.example.com/wp-json/tribe/events/v1/events?page=2"
        pages = [("page=2", {"events": [second], "next_rest_url": None}), ("tribe/events", {"events": [first], "next_rest_url": nxt})]
        occs, ctx, _calls = fetch(self.SRC, pages)
        self.assertEqual(([o.title for o in occs], ctx.capped), (["One", "Two"], False))
        occs, ctx, _calls = fetch({**self.SRC, "max_pages": 1}, pages)
        self.assertEqual(([o.title for o in occs], ctx.capped), (["One"], True))
        for bad in ("https://other.example.net/p2", "ftp://chamber.example.com/p2"):
            with self.assertRaisesRegex(es.SourceError, "another host"):
                self.read(first, next_rest_url=bad)

    def test_categories_reach_the_filters(self):
        ev = dict(tribe_event(1, "Mixer", "2026-12-10 19:00:00", "2026-12-10 20:00:00"), categories=[{"name": "Members only"}])
        self.assertEqual(self.read(ev, src={"exclude_category": ["Members"]})[0], [])
        self.assertEqual(len(self.read(ev, src={"only_category": ["Members"]})[0]), 1)


class TestLibraryCalendar(unittest.TestCase):
    def read(self, *events, **src):
        return fetch({"type": "librarycalendar_json", "feed_url": LIBFEED, **src}, [("feed/json", list(events))])[0]

    def test_which_events(self):
        def ev(n, **over):
            return {**lib_event(n, "Event %d" % n, "2026-12-10T14:00:00", "2026-12-10T15:00:00",
                                ptype="Films" if n == 2 else "Family Events"), **over}

        self.assertEqual([o.title for o in self.read(ev(1), ev(2), ev(3, public=False), ev(4, moderation_state="draft"))],
                         ["Event 1", "Event 2"])
        self.assertEqual([o.title for o in self.read(ev(1), ev(2), include_program_types=["Films"])], ["Event 2"])

    def test_fields(self):
        ev = lib_event(1, "Craft Hour (FULL)", "2026-12-10T14:00:00", "2026-12-10T15:00:00", reg=True)
        ev.update(timezone="America/Chicago", registration_end="2026-12-09T12:00:00", offsite_address="<p>Town Hall</p>")
        o = self.read(ev, address="1 Library Lane")[0]
        self.assertEqual((times([o])[0][2:], o.venue, o.address), (("15:00", "16:00"), "Town Hall", ""))
        self.assertEqual((o.registration, o.registration_url),
                         ("Required (opens Nov 20, closes Dec 9); listed as FULL", "https://library.example.org/event/1"))
        o = self.read(lib_event(1, "Craft Hour", "2026-12-10T14:00:00", "2026-12-10T15:00:00"), address="1 Library Lane")[0]
        self.assertEqual((o.venue, o.address, o.registration, o.notes),
                         ("Exampleton Public Library", "1 Library Lane", "", ["Ages: Children."]))


class TestIcs(unittest.TestCase):
    def read(self, *events, days=400, **src):
        occs, self.ctx, _calls = fetch({"type": "ics_feed", "feed_url": FEED, **src}, [("schedule", feed(*events))], days=days)
        return occs

    def days(self, start, *rules, days=400):
        """The days of a series without a clock time."""
        return [str(o.day) for o in self.read(vevent("s", "S", "DTSTART;VALUE=DATE:" + start, extra=rules), days=days)]

    def test_months_of_a_rule(self):
        self.assertEqual(self.days("20261215", "RRULE:FREQ=MONTHLY;BYMONTH=1,3,12"), ["2026-12-15", "2027-01-15", "2027-03-15", "2027-12-15"])
        self.assertEqual(self.days("20261215", "RRULE:FREQ=WEEKLY;BYMONTH=12", days=60), ["2026-12-15", "2026-12-22", "2026-12-29"])
        self.assertEqual(self.days("20261215", "RRULE:FREQ=YEARLY;BYMONTH=2,12"), ["2026-12-15", "2027-02-15", "2027-12-15"])

    def test_a_running_event_of_an_older_series(self):
        """Every second week from Sunday to Thursday; the one that began two days ago is still on."""
        occs = self.read(vevent("s", "Camp", "DTSTART;VALUE=DATE:20261108", "DTEND;VALUE=DATE:20261113", ["RRULE:FREQ=WEEKLY;INTERVAL=2"]), days=14)
        self.assertEqual([str(o.day) for o in occs if o.day >= TODAY], ["2026-12-%02d" % d for d in (8, 9, 10, 20, 21, 22, 23, 24)])

    def test_a_changed_date_whose_series_is_not_in_the_feed(self):
        occs = self.read(vevent("s", "Moved", "20261212T190000", extra=["RECURRENCE-ID:20261210T190000"]))
        self.assertEqual((times(occs), occs[0].key), ([("Moved", "2026-12-12", "19:00", None)], "src:s/20261210"))

    def test_one_uid_twice(self):
        occs = self.read(vevent("s", "One", "20261212T190000"), vevent("s", "Two", "20261213T190000"))
        self.assertEqual(([o.title for o in occs], self.ctx.parse_errors), (["One"], 1))

    def test_description_and_alarms(self):
        alarms = [x for n in (5, 10, 15, 20) for x in ("BEGIN:VALARM", "TRIGGER:-PT%dM" % n, "ACTION:DISPLAY", "END:VALARM")]
        ev = vevent("s", "One", "20261212T190000", extra=["DESCRIPTION:Bring a chair", *alarms])
        self.assertEqual([(o.description, o.alarms) for o in self.read(ev)], [("Bring a chair", [])])
        self.assertEqual([(o.description, o.alarms) for o in self.read(ev, use_description=False, keep_alarms=True)],
                         [("", ["-PT5M", "-PT10M", "-PT15M"])])


class TestMeetingsAndCommunities(unittest.TestCase):
    def test_civicclerk_page_limit(self):
        nxt = "https://exampleton.api.civicclerk.com/v1/Events?skip=1"
        _o, ctx, calls = fetch({"type": "civicclerk", "client": "exampleton", "max_pages": 2},
                               [("Events", {"value": [clerk(1, "Council", "2026-12-10T19:00:00Z")], "@odata.nextLink": nxt})])
        self.assertEqual((len(calls), ctx.capped), (2, True))

    def test_communico_address(self):
        occs = fetch({"type": "communico", "base_url": "https://lib.example", "address": "1 Library Lane"},
                     [("eeventcaldata", [communico(1, "Film", "2026-12-10 19:00:00", "2026-12-10 20:00:00")])])[0]
        self.assertEqual(occs[0].address, "1 Library Lane")

    def test_localist_offset(self):
        occs = fetch({"type": "localist", "base_url": "https://cal.example"},
                     [("events", {"events": [localist(1, "Talk", "2026-12-10T18:00:00-08:00", "2026-12-10T19:00:00-08:00")]})])[0]
        self.assertEqual(times(occs), [("Talk", "2026-12-10", "21:00", "22:00")])


    def test_libcal_all_day_and_the_last_day(self):
        item, page = community.TestLibCal.item, community.TestLibCal.page
        occs = fetch({"type": "libcal", "base_url": "https://x.libcal.com", "days_ahead": 10}, [("list", page([
            item("1", title="Closed", startdt="2026-12-10 00:00:00", enddt="2026-12-11 23:59:59", all_day=True),
            item("4", title="Holiday", startdt="2026-12-12 00:00:00", enddt="", all_day=True),
            item("2", title="Last", startdt="2026-12-18 10:00:00", enddt="2026-12-18 11:00:00"),
            item("3", title="Later", startdt="2026-12-19 10:00:00", enddt="2026-12-19 11:00:00")]))])[0]
        self.assertEqual(times(occs), [("Closed", "2026-12-10", None, None), ("Closed", "2026-12-11", None, None),
                                       ("Holiday", "2026-12-12", None, None), ("Last", "2026-12-18", "10:00", "11:00")])

    def test_an_assabet_month_without_events(self):
        """The page of a month that has nothing yet is no fault; any other page without events may be one."""
        body = '<body class="calendar institution-x month-%s year-2026 "><div class="listing-event event %s">x</div></body>'
        for page, unread in ((body % ("december", "branch-closed cf"), 0), ("<body>Back soon</body>", 1),
                             (body % ("november", "branch-closed cf"), 1), (body % ("december", "event-story-time cf"), 1)):
            _o, ctx, _calls = fetch({"type": "assabet", "client": "x", "days_ahead": 5}, [("calendar", page)])
            self.assertEqual((ctx.unread, ctx.items_seen), (unread, 0), page)

    def test_apptegy_all_day(self):
        item, page = community.TestApptegy.item, community.TestApptegy.page
        occs = fetch(community.TestApptegy.SRC, [("page_no=1", page([
            item(1, title="Recess", all_day=True, start_at="2026-12-23T00:00:00.000-05:00", end_at="2026-12-24T23:59:59.000-05:00"),
            item(2, title="Snow day", all_day=True, start_at="2026-12-28T00:00:00.000-05:00", end_at=None)]))])[0]
        self.assertEqual(times(occs), [("Recess", "2026-12-23", None, None), ("Recess", "2026-12-24", None, None),
                                       ("Snow day", "2026-12-28", None, None)])

    def test_the_score_of_a_game_that_is_on(self):
        """The score of a running game changes by the minute: only a finished one gets into the title."""
        team = lambda name, score: {"team": {"name": name}, "score": score}
        def game_(state):
            return {"gamePk": 1, "gameDate": "2026-12-10T23:00:00Z", "officialDate": "2026-12-10",
                    "status": {"detailedState": state, "abstractGameState": "Final" if state == "Final" else "Live"},
                    "teams": {"away": team("Otters", 3), "home": team("Goats", 2)}}
        for state, want in (("In Progress", "Otters at Goats"), ("Final", "Otters at Goats (3-2)")):
            occs = fetch({"type": "mlb_schedule", "team": 1, "show_scores": True}, [("schedule", {"dates": [{"games": [game_(state)]}]})])[0]
            self.assertEqual(occs[0].title, want)

    def test_json_feed_asks_for_days_ahead(self):
        src = {"type": "json_feed", "feed_url": "https://x.example/e?from={today}&to={horizon}", "fields": {"title": "t", "start": "s"}}
        for over, want in (({}, "from=2026-12-08&to=2027-04-07"), ({"days_ahead": 7}, "from=2026-12-08&to=2026-12-15")):
            calls = fetch({**src, **over}, [("/e?", [{"t": "Fair", "s": "2026-12-10"}])])[2]
            self.assertTrue(calls[0][0].endswith(want), calls[0][0])


def occ(key, title, day="2026-12-12", hour=None, src="a", **kw):
    """One entry as a source gives it."""
    day = dt.date.fromisoformat(day)
    start = T.combine(day, dt.time(hour), TZ) if hour is not None else None
    return es.Occ(src, "%s:%s" % (src, key), title, day, start, start and start + dt.timedelta(hours=1), source_name=src, **kw)


class TestMerging(unittest.TestCase):
    CAL = {"name": "c", "timezone": "America/New_York"}

    def groups(self, *occs, threshold=0.6):
        """The keys that ended up in one entry each."""
        return sorted(sorted(o.key for o in g.occs) for g in es.group_occs(list(occs), {}, threshold)[0])

    def test_only_on_the_same_day(self):
        a, b = occ("1", "Winter Concert"), occ("2", "Winter Concert", src="b")
        self.assertEqual(self.groups(a, b), [["a:1", "b:2"]])
        self.assertEqual(self.groups(a, occ("2", "Winter Concert", day="2026-12-13", src="b")), [["a:1"], ["b:2"]])

    def test_match_threshold_of_the_calendar(self):
        def pages():
            return {FEED: feed(vevent("a", "Winter Concert Choir Brass Band", "20261212T190000")),
                    FEED + "2": feed(vevent("b", "Winter Concert Strings Piano Band", "20261212T190000"))}
        two = source() + [dict(source()[0], id="team2", feed_url=FEED + "2")]
        for threshold, want in ((0.6, 1), (0.7, 2)):
            e = Env(pages(), filters={}, source=two, match_threshold=threshold)
            e.run()
            self.assertEqual(len(e.dav.items), want)

    def test_the_first_source_wins_and_the_others_fill_in(self):
        a = occ("1", "Fair", hour=10, priority=1, venue="Park", description="Rides", cost="Free")
        b = occ("2", "Town Fair", src="b", priority=5, website="https://fair.example/", status="POSTPONED")
        (g,), _n = es.group_occs([a, b], {}, 0.6)
        e = es.build_entry(g, self.CAL, {})
        self.assertEqual((e.title, e.location, e.url, e.status), ("POSTPONED: Town Fair", "Park", "https://fair.example/", "POSTPONED"))
        for text in ("Rides", "Cost: Free", "10:00 AM", "Website: https://fair.example/", "Status: POSTPONED"):
            self.assertIn(text, e.description)

    def test_status_line(self):
        (g,), _n = es.group_occs([occ("1", "Fair", status="CANCELLED")], {}, 0.6)
        e = es.build_entry(g, self.CAL, {})
        self.assertEqual((e.title, e.description.splitlines()[0]), ("CANCELLED: Fair", "Status: CANCELLED"))

    def test_rain_dates(self):
        rx = r"(?i)\s*[-:]?\s*\brain date\b.*$"
        def run(days):
            day = dt.date(2026, 12, 12) + dt.timedelta(days=days)
            out = es.attach_rain_dates([occ("1", "Street Fair"), occ("2", "Street Fair - Rain Date", day=str(day))], rx)
            return [(o.title, o.rain_date) for o in out]
        self.assertEqual(run(1), [("Street Fair", "Sunday, December 13, 2026")])
        self.assertEqual(run(21), [("Street Fair", "Saturday, January 2, 2027")])
        self.assertEqual(run(22), [("Street Fair", ""), ("Street Fair - Rain Date", "")])       # some other time: an entry of its own
        self.assertEqual(run(0)[1:], [("Street Fair - Rain Date", "")])
        e = Env({FEED: feed(vevent("a", "Street Fair", "20261212T100000"), vevent("b", "Street Fair (Ersatztermin)", "20261213T100000"))},
                filters={}, source=source(), rain_date_pattern=r"\s*\(Ersatztermin\)")
        e.run()
        self.assertEqual([t for _d, t in e.dav.summaries()], ["Street Fair"])
        self.assertIn("Rain date: Sunday\\, December 13", unfold(next(iter(e.dav.items.values()))[1]))


class TestEntries(unittest.TestCase):
    def test_created_stays_and_the_sequence_goes_up(self):
        e = Env({FEED: feed(game("s", "Game", "20261210T190000Z", "20261210T200000Z"))}, filters={}, source=source())
        e.run()
        (href, (etag, text)), = e.dav.items.items()
        old = "20260101T000000Z"
        e.dav.items[href] = (etag, text.replace(text.split("CREATED:")[1][:16], old))
        for n, title in enumerate(("Game (moved)", "Game (moved again)"), 1):
            e.web.pages[FEED] = feed(game("s", title, "20261210T190000Z", "20261210T200000Z"))
            self.assertEqual(e.run()[1]["updated"], 1)
            text = e.dav.items[href][1]
            self.assertIn("CREATED:%s\r\n" % old, text)
            self.assertIn("SEQUENCE:%d\r\n" % n, text)
            self.assertNotIn("LAST-MODIFIED:" + old, text)

    def test_folding_counts_bytes_and_cuts_no_character(self):
        for line in ("SUMMARY:" + "\u017c" * 200, "SUMMARY:x" + "\U0001f3ba" * 90, "SUMMARY:" + "a" * 67, "SUMMARY:" + "a" * 68):
            parts = es.fold(line).split("\r\n")
            self.assertLessEqual(max(len(p.encode()) for p in parts), 75)
            self.assertEqual(parts[0] + "".join(p[1:] for p in parts[1:]), line)
            self.assertTrue(all(p.startswith(" ") for p in parts[1:]))

    def test_offsets(self):
        for kw, want in (({"hours": -5}, "-0500"), ({"hours": 5, "minutes": 30}, "+0530"), ({}, "+0000"),
                         ({"hours": -4, "minutes": -56, "seconds": -2}, "-045602")):
            self.assertEqual(es._utc_offset(dt.timedelta(**kw)), want)

    def test_length_of_an_event_without_an_end(self):
        for over, want in (({}, "20261209T220000"), ({"default_duration_minutes": 90}, "20261209T223000")):
            e = Env({FEED: feed(vevent("s", "Game", "20261210T020000Z"))}, filters={}, source=source(), **over)
            e.run()
            self.assertIn("DTEND;TZID=America/New_York:" + want, next(iter(e.dav.items.values()))[1])

    def test_an_end_before_the_start_is_no_end(self):
        at = T(2026, 12, 10, 19, tzinfo=TZ)
        for hours in (0, -1, -24, -240):
            self.assertEqual(times(es.split_days("x", "x:1", "X", at, at + dt.timedelta(hours=hours), TZ)),
                             [("X", "2026-12-10", "19:00", None)])


class TestSourceHealth(unittest.TestCase):
    def test_a_source_that_is_mostly_unreadable_failed(self):
        """Half of the items (three at least) cannot be read: the layout has changed, nothing is taken from it."""
        good = [game("g%d" % n, "Game %d" % n, "202612%dT190000Z" % (10 + n), "202612%dT200000Z" % (10 + n)) for n in range(5)]
        bad = [vevent("b%d" % n, "Bad", "someday") for n in range(4)]
        for events, failed in ((good + bad[:3], 0), (good[:4] + bad, 1), (good[:1] + bad[:2], 0), (good[:1] + bad[:3], 1)):
            e = Env({FEED: feed(*events)}, filters={}, source=source())
            rc, c = e.run()
            self.assertEqual((rc, c["sources_failed"], c["added"]), (failed, failed, 0 if failed else len(events) - c["parse_errors"]))

    def test_history_is_frozen(self):
        def fair(title):
            return vevent("f", title, "DTSTART;VALUE=DATE:20261210", "DTEND;VALUE=DATE:20261213")
        e = Env({FEED: feed(game("s", "Game", "20261209T190000Z", "20261209T200000Z"), fair("Fair"))}, filters={}, source=source())
        e.run()
        e.today = dt.date(2026, 12, 11)                      # the game is over, the fair is in its second day
        e.web.pages[FEED] = feed(game("s", "Game (3-2)", "20261209T190000Z", "20261209T200000Z"), fair("Big Fair"))
        rc, c = e.run()
        self.assertEqual((rc, c["updated"], c["added"], c["frozen"]), (0, 2, 0, 1))
        self.assertEqual([t for _d, t in e.dav.summaries()], ["Game", "Fair", "Big Fair", "Big Fair"])
        # the same game again on a later day: an entry of its own, what was stays
        e.web.pages[FEED] = feed(game("s", "Game", "20261228T190000Z", "20261228T200000Z"), fair("Big Fair"))
        self.assertEqual(e.run()[1]["added"], 1)
        self.assertEqual([(d[:8], t) for d, t in e.dav.summaries() if t == "Game"], [("20261209", "Game"), ("20261228", "Game")])

    def test_a_mirror_calendar_without_sources_deletes_nothing(self):
        e = Env({FEED: feed(game("s", "Game", "20261210T190000Z", "20261210T200000Z"))}, filters={}, mirror_delete=True, source=source())
        for _n in range(2):
            e.run()
        before = dict(e.dav.items)
        self.assertFalse([t for t in e.levels("info") if "no_sources" in t])
        e.cal["source"] = []
        _rc, c = e.run()
        self.assertEqual((c["deleted"], e.dav.items), (0, before))


    def test_force_does_not_wait_for_the_next_try(self):
        e = Env({FEED: 500}, filters={}, source=source())
        for _n in range(4):
            e.run(advance_h=9)
        e.web.pages[FEED] = feed(game("s", "Game", "20261210T190000Z", "20261210T200000Z"))
        self.assertEqual(e.run(advance_h=0)[1]["sources_skipped"], 1)
        self.assertEqual(e.run(advance_h=0, force=True)[1]["added"], 1)


class TestCalendarFile(unittest.TestCase):
    def env(self, *events):
        return FileEnv({FEED: feed(*events)}, filters={}, source=source())

    def test_who_reads_the_file_gets_the_old_or_the_new_one(self):
        e = self.env(game("s", "Game", "20261210T190000Z", "20261210T200000Z"))
        e.run()
        before = e.text()
        with open(e.path, "rb") as reader:               # a web server that is sending it
            first = reader.read(100)
            e.web.pages[FEED] = feed(game("s", "Another game", "20261210T190000Z", "20261210T200000Z"))
            e.run()
            self.assertEqual((first + reader.read()).decode(), before)
        self.assertIn("SUMMARY:Another game", e.text())

    def test_a_file_without_its_end_or_start(self):
        e = self.env(game("s", "Game", "20261210T190000Z", "20261210T200000Z"))
        e.run()
        good = e.text()
        for bad in (good[:good.index("BEGIN:VTIMEZONE")], "x" + good, good + "x"):
            with open(e.path, "wb") as f:
                f.write(bad.encode())
            self.assertEqual(e.run()[0], 2, bad[:60])
            self.assertEqual(e.text(), bad)

    def test_the_time_zone_covers_every_entry(self):
        e = self.env(game("a", "First", "20261210T190000Z", "20261210T200000Z"), game("b", "Second", "20270710T190000Z", "20270710T200000Z"))
        e.run()
        zone = e.text().split("BEGIN:VTIMEZONE")[1].split("END:VTIMEZONE")[0]
        starts = sorted(x[:8] for x in zone.split("DTSTART:")[1:])
        self.assertLess(starts[0], "20260601")             # an observance before the first entry
        self.assertIn("20270314", starts)                  # and the summer time of the second


class TestCommandLine(unittest.TestCase):
    """What [global] and the options promise, through main()."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=BASE.name)
        self.web = Web({FEED: feed(vevent("s", "Game", "%sT190000Z" % (dt.date.today() + dt.timedelta(days=9)).strftime("%Y%m%d")))})
        self.handler = Capture()

    def main(self, *argv, glob="min_delay = 0", cal="", src="", public=True):
        with open(self.dir + "/c.toml", "w") as f:
            f.write('[global]\nstate_dir = "%s/state"\n%s\n[[calendar]]\nname = "town"\ndisplay_name = "Town"\ntimezone = "UTC"\n'
                    'file = "%s/town.ics"\n%s\n[[calendar.source]]\nid = "team"\nname = "T"\ntype = "ics_feed"\nfeed_url = "%s"\n%s\n' % (
                        self.dir, glob, self.dir, cal, FEED, src))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(es, "default_resolver", lambda host: ["93.184.216.34" if public else "10.0.0.5"]), \
                mock.patch.object(es, "syslog_handler", lambda *a: self.handler):
            rc = es.main(["--config", self.dir + "/c.toml", *argv], transport=self.web, environ={})
        return rc, out.getvalue(), err.getvalue()

    def built(self, *argv, **kw):
        """The arguments the Fetcher got."""
        with mock.patch.object(es, "Fetcher", side_effect=es.FetchError("stop")) as made, contextlib.suppress(es.FetchError):
            self.main(*argv, **kw)
        return made.call_args.kwargs

    def test_the_fetcher_gets_the_settings(self):
        now = time.time()
        kw = self.built("run", glob="")
        self.assertEqual((kw["timeout"], kw["min_delay"], kw["allow_private"], kw["offline"]), (30, 3, [], False))
        self.assertAlmostEqual(kw["deadline"] - now, 45 * 60, delta=20)
        kw = self.built("run", "--offline", glob='timeout = 7\nmin_delay = 9.5\nallow_private_hosts = ["x"]\nrun_deadline_minutes = 2')
        self.assertEqual((kw["timeout"], kw["min_delay"], kw["allow_private"], kw["offline"]), (7, 9.5, ["x"], True))
        self.assertAlmostEqual(kw["deadline"] - now, 120, delta=20)

    def test_offline_needs_no_robots_txt_and_is_no_failure(self):
        self.assertEqual(self.main("run")[0], 0)             # the site has no robots.txt: a 404, not in the cache
        with open(self.dir + "/state/state.json", encoding="utf-8") as f:
            state = f.read()
        n = len(self.web.calls)
        os.unlink(self.dir + "/town.ics")
        rc, out, err = self.main("run", "--offline")
        self.assertEqual((rc, out.count("ADD "), len(self.web.calls)), (0, 1, n), err)
        for name in os.listdir(self.dir + "/state/http-cache"):
            os.unlink(self.dir + "/state/http-cache/" + name)
        rc, _out, err = self.main("run", "--offline")
        self.assertEqual((rc, "offline and not cached" in err), (1, True), err)
        with open(self.dir + "/state/state.json", encoding="utf-8") as f:
            self.assertEqual(f.read(), state)                # so the next real run is not put off

    def test_old_cache_files_go_after_a_run(self):
        self.main("run")
        cache = self.dir + "/state/http-cache"
        for name, days in (("old", 31), ("new", 29)):
            for ext in (".meta", ".body"):
                open(cache + "/" + name + ext, "w").close()
                os.utime(cache + "/" + name + ext, (time.time() - days * 86400,) * 2)
        self.main("run", "--dry-run")
        self.assertIn("old.meta", os.listdir(cache))
        self.main("run")
        self.assertEqual([x for x in ("old.meta", "old.body", "new.meta", "new.body") if x in os.listdir(cache)], ["new.meta", "new.body"])
        self.main("run", glob="min_delay = 0\ncache_max_age_days = 20")
        self.assertNotIn("new.meta", os.listdir(cache))

    def test_syslog_only_for_real_runs(self):
        self.main("run")
        self.assertEqual(self.handler.records, [])
        on = "min_delay = 0\nsyslog = true"
        self.main("run", "--dry-run", glob=on)
        self.main("status", glob=on)
        self.assertEqual(self.handler.records, [])
        self.main("run", glob=on)
        self.assertTrue(any("summary calendar=town" in t for t in self.handler.records))

    def test_the_state_is_kept_and_shown(self):
        self.web.pages[FEED] = 429
        rc, _out, _err = self.main("run")
        self.assertEqual(rc, 1)
        n = len(self.web.calls)
        _rc, out, _err = self.main("status")
        self.assertIn("host feeds.example.org asked us to wait until", out)
        self.assertIn(": not read yet, 1 failed try (the site answered 429: too many requests)", out)
        self.assertEqual(self.main("run")[0], 0)             # skipped: not its turn yet
        rc, _out, err = self.main("run", "--force")          # its turn, but the site asked us to wait
        self.assertEqual((rc, "asked us to wait" in err), (1, True), err)
        self.assertEqual(len(self.web.calls), n)

    def test_status_says_that_a_plan_was_held(self):
        rc, out, err = self.main("run", cal="max_initial_import = 0")
        self.assertEqual((rc, "too_many_changes" in err), (1, True))
        self.assertIn("LAST RUN BLOCKED: 1 planned changes", self.main("status")[1])
        self.assertEqual(self.main("run", "--force", cal="max_initial_import = 0")[0], 0)
        self.assertNotIn("BLOCKED", self.main("status")[1])

    def test_status_for_programs(self):
        """status --json: the names of docs/configuration.md and no others, before a run and after good and bad ones."""
        def status(**config):
            """What it prints, as a program reads it."""
            rc, out, _err = self.main("status", "--json", **config)
            self.assertEqual(rc, 0)
            return json.loads(out)
        source = {"id": "team", "last_ok": None, "failures": 0, "items": None, "kept": None, "error": None,
                  "next_try": None}
        town = {"name": "town", "target": self.dir + "/town.ics", "last_attempt": None, "last_success": None,
                "caldav_failures": None, "blocked_changes": 0, "last_counts": {}, "sources": [source]}
        self.assertEqual(status(), {"format": 1, "calendars": [town], "hosts": []})
        self.main("run", cal="max_initial_import = 0")
        self.assertEqual(status()["calendars"][0]["blocked_changes"], 1)
        self.main("run")
        good = status()["calendars"][0]
        time_of = r"\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z"
        for value in (good["last_attempt"], good["last_success"], good["sources"][0]["last_ok"]):
            self.assertRegex(value, time_of)
        self.assertEqual(good["sources"], [dict(source, items=1, kept=1, last_ok=good["sources"][0]["last_ok"])])
        counts = good["last_counts"]
        self.assertEqual((good["blocked_changes"], counts["added"], counts["sources_ok"]), (0, 1, 1))
        self.web.pages[FEED] = 429
        self.assertEqual(self.main("run")[0], 1)
        bad = status()
        team = bad["calendars"][0]["sources"][0]
        self.assertEqual((team["failures"], team["items"], team["kept"], team["last_ok"]),
                         (1, 1, 1, good["sources"][0]["last_ok"]))
        self.assertIn("429", team["error"])
        self.assertRegex(team["next_try"], time_of)
        self.assertEqual([h["host"] for h in bad["hosts"]], ["feeds.example.org"])
        self.assertRegex(bad["hosts"][0]["blocked_until"], time_of)
        # damaged values are not known, and what is printed stays JSON
        with open(self.dir + "/state/state.json", "w", encoding="utf-8") as f:
            f.write('{"calendars": {"town": {"last_attempt": 5, "last_plan_blocked": "x", '
                    '"last_summary": {"added": NaN, "held": 2}, "sources": {"team": {"last_ok": [], "last_kept": "x", '
                    '"next_try": 1e300}}}}}')
        self.assertEqual(status(), {"format": 1, "calendars": [dict(town, last_counts={"held": 2})], "hosts": []})

    def test_status_for_programs_ends_as_before(self):
        self.assertEqual(self.main("status", "--json", "--calendar", "town")[0], 0)
        rc, out, err = self.main("status", "--json", "--calendar", "other")
        self.assertEqual((rc, out, "no calendar is named" in err), (3, "", True))
        rc, out, err = self.main("status", "--json", src='unknown = 1')          # a warning does not stand in the JSON
        self.assertEqual((rc, json.loads(out)["format"], "config_unknown_key" in err), (0, 1, True))

    def test_the_names_of_status_for_programs_are_documented(self):
        with open(os.path.join(os.path.dirname(es.__file__), "docs", "configuration.md"), encoding="utf-8") as f:
            part = f.read().split("\n## Status for programs\n")[1].split("\n## ")[0]
        data = json.loads(self.main("status", "--json")[1])
        calendar, = data["calendars"]
        names = [*data, *calendar, *calendar["sources"][0], "host", "blocked_until"]
        self.assertEqual(set(names), {n for row in part.splitlines() if row.startswith("| `")
                                      for n in re.findall(r"`(\w+)`", row.split(" | ")[0])})

    def test_a_calendar_that_is_switched_off(self):
        rc, out, _err = self.main("run", cal="enabled = false")
        self.assertEqual((rc, "ADD" in out, os.path.exists(self.dir + "/town.ics"), self.web.calls), (0, False, False, []))


class TestTooLong(unittest.TestCase):
    """An exhibition of two months: left out and counted, no failure of the source and no reason to hold the deletes."""

    def test_every_way_in(self):
        a, b = "2026-12-10", "2027-02-20"
        ics = lambda *extra: vevent("s", "Show", "DTSTART;VALUE=DATE:20261210", "DTEND;VALUE=DATE:20270220", extra)
        for src, pages in (
                ({"type": "ics_feed", "feed_url": FEED}, [("schedule", feed(ics()))]),
                ({"type": "ics_feed", "feed_url": FEED}, [("schedule", feed(ics("RECURRENCE-ID;VALUE=DATE:20261210")))]),
                ({"type": "jsonld_page", "page_url": SITE}, [("events", ld_page("Show", a, b))]),
                ({"type": "tribe_events", "base_url": SITE}, [("tribe", {"events": [
                    tribe_event(1, "Show", a + " 00:00:00", b + " 23:59:59", all_day=True)]})]),
                ({"type": "librarycalendar_json", "feed_url": LIBFEED}, [("feed", [lib_event(1, "Show", a + "T10:00:00", b + "T17:00:00")])]),
                ({**TestCivicPlus.SRC}, [("month=12", cp_page({25: [cp_li(1, "Show", "December 10, 2026 - February 20, 2027")]}))]),
                ({"type": "rss_feed", "feed_url": SITE}, [("events", rss("<title>Show</title><startdate>%s</startdate><enddate>%s</enddate>" % (a, b)))])):
            occs, ctx, _calls = fetch(src, pages)
            self.assertEqual((occs, ctx.items_seen, ctx.too_long, ctx.parse_errors), ([], 1, 1, 0), src["type"])

    def test_a_museum_with_three_shows_is_read_and_mirrored(self):
        shows = [vevent("show%d" % n, "Show", "DTSTART;VALUE=DATE:20261210", "DTEND;VALUE=DATE:20270220") for n in range(3)]
        talks = [game("t%d" % n, "Talk %d" % n, "202612%dT190000Z" % (10 + n), "202612%dT200000Z" % (10 + n)) for n in range(2)]
        e = Env({FEED: feed(*shows, *talks)}, filters={}, mirror_delete=True, source=source())
        rc, c = e.run()
        self.assertEqual((rc, c["added"], c["parse_errors"]), (0, 2, 0), e.lines)
        self.assertTrue(any("too_long" in t and "count=3" in t for t in e.levels("info")))
        e.web.pages[FEED] = feed(*shows, talks[0])
        self.assertEqual(e.run()[1]["deleted"], 1)


class TestSettings(unittest.TestCase):
    def test_the_password_is_the_first_line_of_its_file(self):
        path = os.path.join(tempfile.mkdtemp(dir=BASE.name), "pass")
        for text in ("s3cret word", "s3cret word\n", "s3cret word\r\n", "s3cret word\nthe calendar account\n"):
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", newline="") as f:
                f.write(text)
            self.assertEqual(es.read_password({"password_file": path}), "s3cret word")

    def test_max_feed_bytes_of_the_page_types(self):
        for src, part in (({"type": "iqm2", "client": "x"}, "Calendar"), ({"type": "assabet", "client": "x", "days_ahead": 5}, "calendar")):
            page = "<html>pnlMeetings %s</html>" % ("x" * 3000)
            with self.assertRaisesRegex(es.FetchError, "too large"):
                fetch({**src, "max_feed_bytes": 2000}, [(part, page)])
            fetch({**src, "max_feed_bytes": 4000}, [(part, page)])


if __name__ == "__main__":
    unittest.main()
