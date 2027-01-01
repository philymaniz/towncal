# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""What a fault may not do: a source that answers with an error, half a page, something else or nothing,
a CalDAV server that refuses in the middle, a damaged state file, two runs at once. The calendars have
mirror_delete, so whatever the run believes to be gone would really be deleted.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

import test_community as community           # not its test classes by name: they would run here again
import test_councils as councils
import test_meetings as meetings
from test_community import biblio, book_club, communico, localist, revize
from test_general import rss
from test_ics_feed import FEED, feed, game, source, vevent
from test_meetings import clerk, escribe, iqm2_row, iqm2_tip, legistar
from test_own_key import answer, event, key_file
from test_sports import mlb, nhl
from test_towncal import (BASE, COLL, PASSWORD, TODAY, Dav, Env, Web, cp_li, cp_page, es, ld_page, lib_event, sitemap,
                          tribe, tribe_event)

A = ("game-1@example.org", "GAME - A at B", "20261210T020000Z", "20261210T033000Z")
B = ("game-2@example.org", "GAME - C at A", "20261212T020000Z", "20261212T033000Z")
C = ("game-3@example.org", "GAME - A at D", "20261215T020000Z", "20261215T033000Z")
SITE = "https://events.example.org/"
MAINTENANCE = "<!DOCTYPE html><html><head><title>Maintenance</title></head><body><p>Back soon</p></body></html>"


def ld(name, day, url):
    """The script element of one event."""
    return '<script type="application/ld+json">%s</script>' % json.dumps(
        {"@type": "Event", "name": name, "startDate": day + "T19:00:00", "url": url})


def sources():
    """One source of every type with the answers of its site: {type: (keys, [(part of the URL, body)])}."""
    day = ("2026-12-10", "2026-12-14", "2026-12-20")
    month = community.TestAssabet("page").page
    return {
        "civicplus_calendar": (
            {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 1, "detail_pages": False},
            [("month=12", cp_page({25: [cp_li(1, "Concert", "December 12, 2026, 3:00 PM - 8:00 PM")]})),
             ("month=1&", cp_page({25: [cp_li(2, "Lecture", "January 12, 2027, 3:00 PM - 8:00 PM")]}))]),
        "jsonld_sitemap": (
            {"sitemap_url": SITE + "sitemap.xml"},
            [("sitemap.xml", sitemap([(SITE + "e/one", "2026-12-01"), (SITE + "e/two", "2026-12-01")])),
             ("e/one", ld_page("Concert", day[0] + "T19:00:00-05:00", None)),
             ("e/two", ld_page("Lecture", day[1] + "T19:00:00-05:00", None))]),
        "jsonld_page": ({"page_url": SITE + "list", "page_max_age_hours": 0},
                        [("list", "<html>" + ld("Concert", day[0], SITE + "1") + ld("Lecture", day[1], SITE + "2") + "</html>")]),
        "tribe_events": ({"base_url": SITE}, [("tribe/events", tribe([
            tribe_event(1, "Concert", day[0] + " 19:00:00", day[0] + " 20:00:00"),
            tribe_event(2, "Lecture", day[1] + " 19:00:00", day[1] + " 20:00:00")]))]),
        "librarycalendar_json": ({"feed_url": SITE + "feed.json"}, [("feed.json", [
            lib_event(1, "Concert", day[0] + "T19:00:00", day[0] + "T20:00:00"),
            lib_event(2, "Lecture", day[1] + "T19:00:00", day[1] + "T20:00:00")])]),
        "ics_feed": ({"feed_url": FEED}, [("schedule", feed(game(*A), game(*B), game(*C)))]),
        "legistar": ({"client": "exampleton"}, [("/events?", [legistar(1, "Council", day[0]), legistar(2, "Zoning", day[1])])]),
        "civicclerk": ({"client": "exampleton"}, [
            ("skip=1", {"value": [clerk(2, "Zoning", day[1] + "T19:00:00Z")]}),
            ("/Events?", {"value": [clerk(1, "Council", day[0] + "T19:00:00Z")],
                          "@odata.nextLink": "https://exampleton.api.civicclerk.com/v1/Events?skip=1"})]),
        "escribe": ({"client": "exampleton"}, [("GetCalendarMeetings", {"d": [
            escribe("a1", "Council", "2026/12/10 09:30:00", "2026/12/10 10:30:00"),
            escribe("a2", "Zoning", "2026/12/14 09:30:00", "2026/12/14 10:30:00")]})]),
        "iqm2": ({"client": "exampleton"}, [("Calendar.aspx", meetings.TestIqm2("page").page(
            iqm2_row(1, iqm2_tip("Thursday, December 10, 2026 7:00 PM", "Council")),
            iqm2_row(2, iqm2_tip("Monday, December 14, 2026 7:00 PM", "Zoning"))))]),
        "communico": ({"base_url": "https://lib.example"}, [("eeventcaldata", [
            communico(1, "Concert", day[0] + " 19:00:00", day[0] + " 20:00:00"),
            communico(2, "Lecture", day[1] + " 19:00:00", day[1] + " 20:00:00")])]),
        "localist": ({"base_url": "https://cal.example"}, [
            ("page=2", {"events": [localist(2, "Lecture", day[1] + "T19:00:00-05:00")], "page": {"current": 2, "total": 2}}),
            ("page=1", {"events": [localist(1, "Concert", day[0] + "T19:00:00-05:00")], "page": {"current": 1, "total": 2}})]),
        "nps_events": ({"park_codes": ["exam"], "api_key_file": key_file()}, [("/events?", answer(event()))]),
        "bibliocommons": ({"client": "exampleton"}, [
            ("page=2", biblio({"e2": book_club("Poetry", day[1] + "T19:00", day[1] + "T20:00")}, 2, 2)),
            ("page=1", biblio({"e1": book_club("Novels", day[0] + "T19:00", day[0] + "T20:00")}, 1, 2))]),
        "revize_calendar": ({"base_url": "https://town.example", "webspace": "exampleton"}, [("calendar_data_handler", [
            revize(1, "Concert", day[0] + "T19:00:00"), revize(2, "Lecture", day[1] + "T19:00:00")])]),
        "libcal": ({"base_url": "https://exampleton.libcal.com"}, [("calendar/list", community.TestLibCal.page([
            community.TestLibCal.item("1"), community.TestLibCal.item("2", title="Chess", startdt="2026-12-28 10:00:00", enddt="2026-12-28 11:00:00")]))]),
        "assabet": ({"client": "exampleton", "days_ahead": 40}, [
            ("2026-december", month(("Knit", "2026-12-10", {}))), ("2027-january", month(("Chess", "2027-01-05", {})))]),
        "recdesk": ({"client": "exampleton"}, [("GetCalendarItems", {"Events": [
            community.TestRecDesk.item(), community.TestRecDesk.item(EventScheduleId=2, StartTimeISO8601="2026-12-17T08:30:00Z")]})]),
        "myrec": ({"client": "exampleton"}, [("GetCalendarPublic", [councils.myrec(), councils.myrec(start="12/17/2026 7:30:00 PM", end="")])]),
        "mobilize": ({"organization": 5}, [("/events", {"data": [councils.mobilize(1, day[0]), councils.mobilize(2, day[1])]})]),
        "oparl": ({"system_url": councils.SYSTEM}, councils.oparl_pages([councils.meeting(1, day[0]), councils.meeting(2, day[1])])),
        "boardbook": ({"organization": 40}, [("Organization/40", councils.board_page(councils.board_row(1), councils.board_row(2, "December 17, 2026 at 7:00 PM")))]),
        "apptegy": ({"organization": 77}, [
            ("page_no=2", community.TestApptegy.page([community.TestApptegy.item(2, title="Play", start_at="2027-01-20T18:00:00.000-05:00",
                                                             end_at=None)])),
            ("page_no=1", community.TestApptegy.page([community.TestApptegy.item(1)], more=True))]),
        "mlb_schedule": ({"team": 1}, [("schedule?", {"dates": [
            {"games": [mlb(1, day[0] + "T23:00:00Z", day[0])]}, {"games": [mlb(2, day[1] + "T23:00:00Z", day[1])]}]})]),
        "nhl_schedule": ({"team": "HIL"}, [("club-schedule", {"games": [
            nhl(1, day[0] + "T23:00:00Z", day[0]), nhl(2, day[1] + "T23:00:00Z", day[1])]})]),
        "json_feed": ({"feed_url": SITE + "e.json", "items": "rows", "fields": {"id": "id", "title": "t", "start": "s"}},
                      [("e.json", {"rows": [{"id": 1, "t": "Concert", "s": day[0]}, {"id": 2, "t": "Lecture", "s": day[1]}]})]),
        "rss_feed": ({"feed_url": SITE + "rss"}, [("rss", rss(*(
            "<title>%s</title><guid>%s</guid><startdate>%sT19:00:00</startdate>" % (t, t, d)
            for t, d in (("Concert", day[0]), ("Lecture", day[1])))))]),
    }


class Site:
    """A fake site: the first page whose part is in the address answers; its body can be replaced by a fault."""

    def __init__(self, pages):
        self.pages = [[part, body if isinstance(body, str) else json.dumps(body)] for part, body in pages]
        self.faults = {}                      # part -> status, body or exception
        self.asked = []                       # the addresses

    def __call__(self, url, headers, timeout, data=None):
        self.asked.append(url)
        if url.endswith("/robots.txt"):
            return 404, {}, b""
        for part, body in self.pages:
            if part in urllib.parse.unquote(url):
                body = self.faults.get(part, body)
                if isinstance(body, Exception):
                    raise body
                if isinstance(body, int):
                    return body, {}, MAINTENANCE.encode()
                return 200, {"etag": '"1"'}, body if isinstance(body, bytes) else body.encode()
        return 404, {}, b""


def world(typ, keys, pages):
    """A mirror calendar with one source, after two good runs."""
    e = Env({}, mirror_delete=True, filters={}, source=[{"id": "s", "name": "S", "type": typ, **keys}])
    e.web = Site(pages)
    for _n in range(2):
        with contextlib.redirect_stderr(io.StringIO()):
            rc, c = e.run()
        if rc or c["parse_errors"]:
            raise AssertionError("%s: the good answer does not work: %s" % (typ, e.lines))
    return e


def run(e, **kw):
    """One run without the warning on stderr."""
    with contextlib.redirect_stderr(io.StringIO()):
        return e.run(**kw)


FAULTS = {"500": 500, "503": 503, "429": 429, "404": 404, "403": 403, "nothing": b"", "a page in place of the feed": MAINTENANCE,
          "an error object": '{"error": "busy", "message": "try later"}', "an empty list": "[]", "null": "null",
          "no text at all": bytes(range(256)) * 4, "no answer": es.FetchError("network: timed out")}
HTML_TYPES = ("civicplus_calendar", "jsonld_sitemap", "jsonld_page", "iqm2", "assabet")


class TestNoFaultDeletes(unittest.TestCase):
    """Every source type, every fault, on every one of its pages: the calendar stays byte for byte."""

    def test_table_has_every_type(self):
        self.assertEqual(set(sources()), set(es.ADAPTERS))

    def check(self, e, before, part, fault, what):
        e.web.faults[part] = fault
        for _n in range(2):                    # also when it lasts
            run(e, advance_h=30)
            self.assertEqual(e.dav.items, before, "%s\n%s" % (what, e.lines))
        e.web.faults.clear()
        rc, _c = run(e, advance_h=30)
        self.assertEqual((rc, e.dav.items), (0, before), "after %s\n%s" % (what, e.lines))

    def test_every_fault_of_every_type(self):
        for typ, (keys, pages) in sources().items():
            for part, body in pages:
                body = body if isinstance(body, str) else json.dumps(body)
                faults = dict(FAULTS)
                if typ not in HTML_TYPES:      # a page cut off is the transport's to see (TestTransport)
                    faults["the first half"] = body[:len(body) // 2]
                if part.startswith("e/"):      # an event page that is gone is gone
                    del faults["404"]
                e = world(typ, keys, pages)    # one calendar for all faults of a page: each ends with a good run
                before = dict(e.dav.items)
                self.assertGreater(len(before), 1, typ)
                for name, fault in faults.items():
                    what = "%s, %s: %s" % (typ, part, name)
                    with self.subTest(what):
                        self.check(e, before, part, fault, what)

    def test_the_site_asks_to_wait_in_the_middle_of_its_pages(self):
        keys, pages = sources()["jsonld_sitemap"]
        e = world("jsonld_sitemap", {**keys, "page_max_age_hours": 0}, pages)
        before = dict(e.dav.items)
        e.web.faults["e/one"] = 429            # after it the host is not asked again, so "two" is unread as well
        for name in os.listdir(os.path.join(e.tmp.name, "cache")):
            os.unlink(os.path.join(e.tmp.name, "cache", name))              # no copies to fall back to
        e.web.pages[0][1] = sitemap([(SITE + "e/three", "2026-12-01"), (SITE + "e/one", "2026-12-01"), (SITE + "e/two", "2026-12-01")])
        e.web.pages.append(["e/three", ld_page("Dance", "2026-12-18T19:00:00-05:00", None)])
        rc, c = run(e)
        self.assertEqual((rc, c["added"], c["deleted"]), (0, 1, 0), e.lines)
        self.assertEqual({k: v for k, v in e.dav.items.items() if k in before}, before)
        self.assertTrue(any("mirror_delete_held" in t and "2 pages could not be read" in t for t in e.levels("info")), e.lines)

    def test_an_event_page_that_is_gone_is_deleted(self):
        keys, pages = sources()["jsonld_sitemap"]
        for status in (404, 410):
            e = world("jsonld_sitemap", keys, pages)
            e.web.faults["e/one"] = status
            rc, c = run(e, advance_h=30)
            self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0, 1, 1), e.lines)


class TestGrowsTooLong(unittest.TestCase):
    """An event of the calendar that its source makes longer than 31 days, or whose end gets a typing error: it
    is still listed, so its entries stay."""

    @staticmethod
    def show(last):
        """An all-day event from December 10 up to the day before last."""
        return vevent("show@example.org", "Holiday Lights", "DTSTART;VALUE=DATE:20261210", "DTEND;VALUE=DATE:" + last)

    def test_the_entries_of_a_mirror_calendar_stay(self):
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(game(*A), game(*B), self.show("20261230"))]])
        before = dict(e.dav.items)
        self.assertEqual(len(before), 22)
        e.web.pages[0][1] = feed(game(*A), game(*B), self.show("20270125"))
        for _n in range(3):
            rc, c = run(e, advance_h=30)
            self.assertEqual((rc, c["deleted"], c["missing"], len(e.dav.items)), (0, 0, 0, 22), e.lines)
            self.assertEqual(e.dav.items, before)
            self.assertEqual(sum("too_long_kept" in t and "entries=20 " in t for t in e.levels("info")), 1, e.lines)
        e.web.pages[0][1] = feed(game(*A), self.show("20270125"))              # it holds nothing else up
        self.assertEqual(run(e, advance_h=30)[1]["deleted"], 1)
        e.web.pages[0][1] = feed(game(*A), game(*B))                           # now it is really gone
        rc, c = run(e, advance_h=30)
        self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0, 20, 2), e.lines)

    def test_a_plain_calendar_does_not_call_them_missing(self):
        e = Env({FEED: feed(game(*A), self.show("20261213"))}, filters={}, source=source())
        run(e)
        e.web.pages[FEED] = feed(game(*A), self.show("20270125"))
        rc, c = run(e)
        self.assertEqual((rc, c["missing"], len(e.dav.items)), (0, 0, 4))

    def test_changes_do_not_reach_the_entries(self):
        """As docs/configuration.md says: no new date and no cancellation until it is short enough again."""
        def lights(start, end, *more):
            return feed(game(*A), vevent("lights@example.org", "Holiday Lights", "DTSTART;VALUE=DATE:" + start,
                                         "DTEND;VALUE=DATE:" + end, more))

        e = world("ics_feed", {"feed_url": FEED}, [["schedule", lights("20261210", "20261213")]])
        before = dict(e.dav.items)
        self.assertEqual(len(before), 4)
        for text in (lights("20270301", "20270420"), lights("20261210", "20270125", "STATUS:CANCELLED")):
            e.web.pages[0][1] = text
            rc, c = run(e, advance_h=30)
            self.assertEqual((rc, c["deleted"], e.dav.items), (0, 0, before), e.lines)
        e.web.pages[0][1] = lights("20261210", "20261213", "STATUS:CANCELLED")
        rc, c = run(e, advance_h=30)
        self.assertEqual((rc, c["updated"], c["deleted"], len(e.dav.items)), (0, 3, 0, 4), e.lines)

    def test_every_way_in(self):
        a, b, late = "2026-12-10", "2026-12-12", "2027-12-12"
        for typ, keys, part, body in (
                ("ics_feed", {"feed_url": FEED}, "schedule", lambda end: feed(vevent("s", "Show", "20261210T150000Z", end.replace("-", "") + "T220000Z"))),
                ("ics_feed", {"feed_url": FEED}, "schedule", lambda end: feed(vevent(
                    "s", "Show", "DTSTART;VALUE=DATE:20261210", "DTEND;VALUE=DATE:" + end.replace("-", ""), ["RECURRENCE-ID;VALUE=DATE:20261210"]))),
                ("jsonld_page", {"page_url": SITE + "list", "page_max_age_hours": 0}, "list", lambda end: ld_page("Show", a, end)),
                ("jsonld_page", {"page_url": SITE + "list", "page_max_age_hours": 0}, "list",
                 lambda end: ld_page("Show", a + "T10:00:00", end + "T17:00:00")),
                ("tribe_events", {"base_url": SITE}, "tribe", lambda end: tribe([tribe_event(1, "Show", a + " 00:00:00", end + " 23:59:59", all_day=True)])),
                ("tribe_events", {"base_url": SITE}, "tribe", lambda end: tribe([tribe_event(1, "Show", a + " 10:00:00", end + " 17:00:00")])),
                ("librarycalendar_json", {"feed_url": SITE + "feed.json"}, "feed", lambda end: json.dumps([
                    lib_event(1, "Show", a + "T10:00:00", end + "T17:00:00")])),
                ("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0, "detail_pages": False},
                 "month=12", lambda end: cp_page({25: [cp_li(1, "Show", "December 10, 2026 - December 12, %s" % end[:4])]})),
                ("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0, "detail_pages": False},
                 "month=12", lambda end: cp_page({25: [cp_li(1, "Show", "December 10, 2026, 3:00 PM - December 12, %s, 5:00 PM" % end[:4])]})),
                ("rss_feed", {"feed_url": SITE + "rss"}, "rss", lambda end: rss(
                    "<title>Show</title><guid>7</guid><startdate>%s</startdate><enddate>%s</enddate>" % (a, end))),
                ("rss_feed", {"feed_url": SITE + "rss"}, "rss", lambda end: rss(
                    "<title>Show</title><guid>7</guid><startdate>%sT10:00:00</startdate><enddate>%sT17:00:00</enddate>" % (a, end)))):
            e = world(typ, keys, [(part, body(b))])
            before = dict(e.dav.items)
            with self.subTest(typ, body=body(late)[:300]):
                self.assertGreater(len(before), 1)
                e.web.pages[0][1] = body(late)
                rc, c = run(e, advance_h=30)
                self.assertEqual((rc, c["deleted"], e.dav.items), (0, 0, before), e.lines)

    def test_one_long_date_of_a_series(self):
        """The other dates of the series are read all the same."""
        weekly = vevent("w", "Club", "20261210T190000Z", "20261210T200000Z", ["RRULE:FREQ=WEEKLY;COUNT=4"])
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(weekly)]])
        before = dict(e.dav.items)
        e.web.pages[0][1] = feed(weekly.replace("COUNT=4", "COUNT=5"),
                                 vevent("w", "Club", "20261217T190000Z", "20271217T200000Z", ["RECURRENCE-ID:20261217T190000Z"]))
        rc, c = run(e, advance_h=30)
        self.assertEqual((rc, c["added"], c["deleted"], len(before)), (0, 1, 0, 4), e.lines)
        self.assertEqual({k: v for k, v in e.dav.items.items() if k in before}, before)


class TestLastCopy(unittest.TestCase):
    """One page of many that cannot be read now: its last good copy serves."""

    def test_the_details_of_an_event_stay(self):
        detail = ('<div itemprop="description">Bring a chair.</div><ul itemprop="documents"></ul>'
                  '<div><span itemprop="address"><span itemprop="streetAddress">Bandstand<br>1 Main St</span></span></div>')
        e = world("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0,
                                         "detail_max_age_hours": 1},
                  [("EID=1", detail), ("month=12", cp_page({25: [cp_li(1, "Concert", "December 12, 2026, 3:00 PM - 8:00 PM")]}))])
        before = dict(e.dav.items)
        self.assertIn("Bring a chair.", list(before.values())[0][1])
        for fault in (500, 429, es.FetchError("network: timed out")):
            e.web.faults["EID=1"] = fault
            rc, c = run(e, advance_h=30)
            self.assertEqual((rc, c["unchanged"], e.dav.items), (0, 1, before), e.lines)
            self.assertTrue(any("page_unavailable" in t and "its last copy is used" in t for t in e.levels("info")), e.lines)
            e.web.faults.clear()                 # the same fault that lasts is named once a week
            run(e, advance_h=30)

    def test_a_detail_page_that_is_gone_is_not_asked_for_in_every_run(self):
        """The event is still in the list, so it stays with the text of the last good copy."""
        e = world("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0,
                                         "detail_max_age_hours": 1},
                  [("EID=1", '<div itemprop="description">Bring a chair.</div><ul itemprop="documents"></ul>'),
                   ("month=12", cp_page({25: [cp_li(1, "Concert", "December 12, 2026, 3:00 PM - 8:00 PM")]}))])
        after = dict(e.dav.items)
        self.assertIn("Bring a chair.", list(after.values())[0][1])
        e.web.faults["EID=1"] = 404
        rc, c = run(e, advance_h=2)
        self.assertEqual((rc, c["unchanged"], c["deleted"], e.dav.items), (0, 1, 0, after), e.lines)
        asked = len(e.web.asked)
        for _n in range(8):
            rc, c = run(e, advance_h=1)
            self.assertEqual((rc, c["unchanged"], c["deleted"], e.dav.items), (0, 1, 0, after), e.lines)
        self.assertEqual(sum("EID=1" in url for url in e.web.asked[asked:]), 3)      # after 1, 2 and 4 hours

    def test_a_detail_page_that_is_refused_holds_no_deletes(self):
        """The list says what is on; the page of an event only adds text to it."""
        def month(*names):
            return cp_page({25: [cp_li(n, name, "December %d, 2026, 3:00 PM - 8:00 PM" % (10 + n)) for n, name in names]})

        for fault in (403, 500, es.FetchError("network: timed out")):
            e = world("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0},
                      [("EID=1", "<html></html>"), ("EID=2", "<html></html>"), ("EID=3", ""), ("month=12", month((1, "Concert"), (2, "Lecture")))])
            e.web.pages[-1][1] = month((1, "Concert"), (3, "Market"))
            e.web.faults["EID=3"] = fault
            rc, c = run(e, advance_h=30)
            self.assertEqual((rc, c["added"], c["deleted"], len(e.dav.items)), (0, 1, 1, 2), e.lines)
            self.assertTrue(any("page_unavailable" in t for t in e.levels("info")), e.lines)

    def test_a_page_over_the_limit_is_not_read(self):
        """Not as its own last copy either: the copy from before it grew stays."""
        keys, pages = sources()["jsonld_sitemap"]
        keys = {**keys, "page_max_age_hours": 0, "max_page_bytes": 3000}
        e = world("jsonld_sitemap", keys, pages)
        before, small = dict(e.dav.items), e.web.pages[1][1]
        e.web.pages[1][1] = ld_page("Concert moved to the hall", "2026-12-10T19:00:00-05:00", None) + "<!--%s-->" % ("x" * 6000)
        said = []
        for _n in range(8):
            rc, c = run(e, advance_h=30)
            self.assertEqual((rc, c["unchanged"], e.dav.items), (0, 2, before), e.lines)
            said.append(sum("page too large" in t and "its last copy is used" in t for t in e.levels("info")))
        self.assertEqual(said, [1, 0, 0, 0, 0, 0, 1, 0])                       # once, and again after a week
        copy = es.Fetcher(os.path.join(e.tmp.name, "cache"), "ua").last_copy(SITE + "e/one")
        self.assertEqual(copy, small)
        # a limit that is new: the copy itself is over it, so there is none
        e.cfg["calendar"][0]["source"][0]["max_page_bytes"] = 200
        e.web.pages[1][1] = small
        e.web.pages[2][1] = "<html></html>"
        rc, c = run(e, advance_h=30)
        self.assertEqual((c["updated"], c["deleted"], e.dav.items), (0, 0, before), e.lines)
        self.assertFalse(any("its last copy is used" in t for t in e.levels("info")), e.lines)

    def test_a_feed_over_the_limit_is_asked_for_once(self):
        web = Web({FEED: feed(game(*A))})
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", transport=web, sleep=lambda s: None)
        with self.assertRaisesRegex(es.FetchError, "too large.*max_feed_bytes"):
            f.get(FEED, max_bytes=100)
        self.assertEqual(sum(FEED in str(c) for c in web.calls), 1)
        self.assertIsNone(f.last_copy(FEED))
        self.assertIn("GAME", f.get(FEED, max_bytes=5000))
        with self.assertRaisesRegex(es.FetchError, "too large"):               # a smaller limit counts for the copy too
            f.get(FEED, max_age=3600, max_bytes=100)

    def long_page(self, etag=True):
        """A fetcher with a fake clock, a page that can grow, and the ETags that the site was asked with."""
        url, page, asked, clock = SITE + "p", ["small"], [], [1e9]

        def site(u, headers, timeout):
            if u.endswith("/robots.txt"):
                return 404, {}, b""
            asked.append(headers.get("If-None-Match"))
            tag = '"%s"' % page[0][:5]
            return (304, {}, b"") if asked[-1] == tag else (200, {"etag": tag} if etag or page[0] == "small" else {}, page[0].encode())

        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", transport=site, sleep=lambda s: None, clock=lambda: clock[0])

        def get(hours, limit=100, **kw):
            clock[0] += hours * 3600
            try:
                return f.get(url, max_age=12 * 3600, max_bytes=limit, **kw)
            except es.FetchError as e:
                self.assertRegex(str(e), "page too large: 5000 bytes > ")
                return "too large", e.status
        return f, page, asked, get, clock

    def test_a_long_page_is_not_asked_for_in_full_each_time(self):
        for first in (True, False):              # with a copy from before it grew, and without one
            f, page, asked, get, clock = self.long_page()
            if first:
                self.assertEqual(get(0), "small")
            asked.clear()
            page[0] = "grown" * 1000
            self.assertEqual(get(13), ("too large", 200))
            self.assertEqual(get(1), ("too large", 200))         # young enough: not asked for at all
            self.assertEqual(asked, ['"small"' if first else None])
            self.assertEqual(get(13), ("too large", 200))
            self.assertEqual(get(1), ("too large", 200))
            self.assertEqual(get(0, stale_before=clock[0] - 7200), ("too large", 200))       # "not modified" counts as asked
            self.assertEqual(asked[1:], ['"grown"'])
            self.assertEqual(get(1, stale_before=clock[0] + 1800), ("too large", 200))       # the sitemap says it is newer
            self.assertEqual(asked[2:], ['"grown"'])
            self.assertEqual(f.last_copy(SITE + "p"), "small" if first else None)
            page[0] = "short"                                    # short again: read, and its own ETag counts
            self.assertEqual([get(13), get(13)], ["short", "short"])
            self.assertEqual(asked[3:], ['"grown"', '"short"'])

    def test_a_higher_limit_counts_at_once(self):
        _f, page, asked, get, _clock = self.long_page()
        get(0)
        page[0] = "grown" * 1000
        self.assertEqual(get(13), ("too large", 200))
        self.assertEqual(get(1, limit=9000), "grown" * 1000)
        self.assertEqual(asked, [None, '"small"', '"small"'])

    def test_a_long_page_without_an_etag(self):
        for first in (True, False):
            _f, page, asked, get, _clock = self.long_page(etag=False)
            if first:
                get(0)
            asked.clear()
            page[0] = "grown" * 1000
            self.assertEqual([get(13), get(1), get(13)], [("too large", 200)] * 3)
            page[0] = "small"
            self.assertEqual(get(13), "small")
            self.assertEqual(asked, ['"small"' if first else None] * 3)     # the ETag of the copy, when there is one

    def test_a_site_that_is_down_is_a_failure_all_the_same(self):
        keys, pages = sources()["jsonld_sitemap"]
        e = world("jsonld_sitemap", {**keys, "page_max_age_hours": 0}, pages)
        e.web.faults.update({"e/one": 500, "e/two": 500})
        rc, c = run(e)
        self.assertEqual((rc, c["sources_failed"], c["held"]), (1, 1, 0), e.lines)


class TestNewState(unittest.TestCase):
    def test_without_the_usual_number_nothing_is_deleted(self):
        """The state is lost and the feed has shrunk: the drop cannot be seen, so this run deletes nothing."""
        keys, pages = sources()["ics_feed"]
        e = world("ics_feed", keys, pages)
        os.unlink(os.path.join(e.tmp.name, "state.json"))
        e.web.faults["schedule"] = feed(game(*A))
        rc, c = run(e)
        self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0, 0, 3))
        self.assertTrue(any("mirror_delete_held" in t and "usual number" in t for t in e.levels("info")), e.lines)
        self.assertEqual(run(e)[1]["deleted"], 2)

    def test_a_drop_that_is_held_stays_held_when_the_state_is_lost(self):
        """What the calendar has of the source stands in for the usual number, so the three days begin."""
        games = [game("g%d" % n, "GAME %d" % n, "202612%dT020000Z" % (10 + n), "202612%dT033000Z" % (10 + n)) for n in range(8)]
        for lost in (True, False):
            e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(*games)]])
            e.web.pages[0][1] = feed(games[0])
            self.assertEqual(run(e)[1]["deleted"], 0)
            if lost:
                os.unlink(os.path.join(e.tmp.name, "state.json"))
            for _n in range(11 if not lost else 12):               # 6 hours apart: 72 hours are not over
                rc, c = run(e)
                self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0, 0, 8), e.lines)
                self.assertTrue(any("source_suspicious" in t and "items=1 before=8" in t for _l, t in e.lines), e.lines)
            self.assertEqual(sum(run(e)[1]["deleted"] for _n in range(2)), 7, e.lines)

    def test_force_says_that_the_drop_is_real(self):
        games = [game("g%d" % n, "GAME %d" % n, "202612%dT020000Z" % (10 + n), "202612%dT033000Z" % (10 + n)) for n in range(8)]
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(*games)]])
        os.unlink(os.path.join(e.tmp.name, "state.json"))
        e.web.pages[0][1] = feed(games[0])
        self.assertEqual(run(e, force=True)[1]["deleted"] + run(e)[1]["deleted"], 7, e.lines)

    def test_a_lost_state_alone_is_no_drop(self):
        """One event of many days, a series, a new source: nothing to be suspicious of."""
        show = vevent("show", "Holiday Lights", "DTSTART;VALUE=DATE:20261210", "DTEND;VALUE=DATE:20261230")
        series = vevent("w", "Club", "20261210T190000Z", "20261210T200000Z", ["RRULE:FREQ=DAILY;COUNT=9"])
        for before, after, deleted in ((feed(show, game(*A), game(*B)), feed(game(*A), game(*B)), 20), (feed(series), feed(series), 0)):
            e = world("ics_feed", {"feed_url": FEED}, [["schedule", before]])
            os.unlink(os.path.join(e.tmp.name, "state.json"))
            e.web.pages[0][1] = after
            gone = [run(e)[1]["deleted"]]
            self.assertFalse([t for _l, t in e.lines if "source_suspicious" in t], e.lines)
            gone.append(run(e)[1]["deleted"])
            self.assertEqual(gone, [0, deleted])


class TestManyPagesGone(unittest.TestCase):
    """Event pages that answer 404 are gone, but not when a site mislays many of them at once."""

    def site(self, count):
        return world("jsonld_sitemap", {"sitemap_url": SITE + "sitemap.xml"}, [
            ("sitemap.xml", sitemap([(SITE + "e/%d-" % n, "2026-12-01") for n in range(count)]))] + [
            ("e/%d-" % n, ld_page("Event %d" % n, "2026-12-%dT19:00:00-05:00" % (10 + n), None)) for n in range(count)])

    def test_it_is_held_like_a_big_drop(self):
        for count, gone, status in ((8, 7, 404), (8, 3, 410), (9, 3, 404), (4, 3, 404)):
            e = self.site(count)
            before = dict(e.dav.items)
            e.web.faults = {"e/%d-" % n: status for n in range(gone)}
            for n in range(3):                       # 30 hours apart: 60 hours after the first
                rc, c = run(e, advance_h=30)
                self.assertEqual((rc, c["deleted"], e.dav.items), (0, 0, before), e.lines)
                self.assertEqual([lv for lv, t in e.lines if "source_suspicious" in t and "%d event pages are gone" % gone in t],
                                 ["info" if n else "warn"], e.lines)
            self.assertEqual(run(e, advance_h=30)[1]["deleted"], gone, e.lines)
            rc, c = run(e, advance_h=30)             # and the new number counts from now on
            self.assertFalse([t for _l, t in e.lines if "source_suspicious" in t], e.lines)

    def test_pages_that_come_back(self):
        e = self.site(8)
        before = dict(e.dav.items)
        e.web.faults = {"e/%d-" % n: 404 for n in range(6)}
        run(e, advance_h=30)
        e.web.faults = {}
        rc, c = run(e, advance_h=30)
        self.assertEqual((rc, c["unchanged"], e.dav.items), (0, 8, before))

    def test_force_and_a_few_pages(self):
        for count, gone, force in ((8, 7, True), (8, 2, False), (12, 3, False)):
            e = self.site(count)
            e.web.faults = {"e/%d-" % n: 404 for n in range(gone)}
            self.assertEqual(run(e, advance_h=30, force=force)[1]["deleted"], gone, e.lines)
        e = self.site(20)                            # a season that ends: the site takes events off its own list
        e.web.pages[0][1] = sitemap([(SITE + "e/%d-" % n, "2026-12-01") for n in range(12)])
        e.web.faults = {"e/%d-" % n: 404 for n in range(3)}
        self.assertEqual(run(e, advance_h=30)[1]["deleted"], 11, e.lines)


class TestForget(unittest.TestCase):
    def test_a_bad_answer_does_not_stay_behind_not_modified(self):
        """The site sent half a feed with the ETag of the whole one: the next request must not be conditional."""
        body, asked = [feed(game(*A), game(*B))[:200]], []

        def site(url, headers, timeout):
            if url.endswith("/robots.txt"):
                return 404, {}, b""
            asked.append(headers.get("If-None-Match"))
            return (304, {}, b"") if headers.get("If-None-Match") == '"v1"' else (200, {"etag": '"v1"'}, body[0].encode())

        e = Env({}, filters={}, source=source())
        e.web = site
        rc, c = e.run()
        self.assertEqual((rc, c["added"]), (1, 0))
        self.assertIn("cut off", repr(e.lines))
        body[0] = feed(game(*A), game(*B))
        rc, c = e.run()
        self.assertEqual((rc, c["added"], asked), (0, 2, [None, None]))
        rc, c = e.run()                         # a good one is asked for with its ETag again
        self.assertEqual((rc, c["unchanged"], asked[2]), (0, 2, '"v1"'))

    def pages(self):
        """Eight event pages, and the list of the requests that the site gets: (address, conditional)."""
        e = world("jsonld_sitemap", {"sitemap_url": SITE + "sitemap.xml", "page_max_age_hours": 0}, [
            ("sitemap.xml", sitemap([(SITE + "e/%d" % n, "2026-12-01") for n in range(8)]))] + [
            ("e/%d" % n, ld_page("Event %d" % n, "2026-12-%dT19:00:00-05:00" % (10 + n), None)) for n in range(8)])
        asked, site = [], e.web

        def web(url, headers, timeout):
            asked.append((url.rpartition("/")[2], "If-None-Match" in headers))
            if url.endswith("/robots.txt"):
                return 200, {"etag": '"r"'}, b"User-agent: *\nDisallow:\n"
            status, rh, body = site(url, headers, timeout)
            return (304, {}, b"") if status == 200 and headers.get("If-None-Match") == rh["etag"] else (status, rh, body)

        def answer(url, headers, timeout, real=site.__call__):
            """An ETag that changes with the page."""
            status, _rh, body = real(url, headers, timeout)
            return status, {"etag": '"%s"' % hash(body)}, body

        site, e.web = answer, web
        run(e)                                       # the pages again, now each with its own ETag
        asked.clear()
        return e, asked

    def test_only_what_was_received_is_forgotten(self):
        """Five of eight pages are a maintenance page: the other three, the sitemap and robots.txt were good."""
        e, asked = self.pages()
        site = e.web
        e.web = lambda url, headers, timeout: (200, {"etag": '"m"'}, MAINTENANCE.encode()) \
            if url[-3:] in ("e/0", "e/1", "e/2", "e/3", "e/4") else site(url, headers, timeout)
        self.assertEqual(run(e, advance_h=30)[0], 1, e.lines)                 # robots.txt is read again as well
        self.assertTrue(any("5 of 8 items unreadable" in t for _l, t in e.lines), e.lines)
        e.web = site
        asked.clear()
        rc, c = run(e, advance_h=1)
        self.assertEqual((rc, c["unchanged"]), (0, 8), e.lines)
        self.assertEqual(asked, [("sitemap.xml", True)] + [(str(n), n > 4) for n in range(8)])

    def test_an_empty_answer_is_asked_for_again(self):
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(game(*A))]])
        asked, real = [], e.web
        real.faults["schedule"] = feed()
        self.assertEqual(run(e)[0], 1)
        self.assertTrue(any("empty: no items" in t for _l, t in e.lines), e.lines)
        e.web = lambda url, headers, timeout: asked.append("If-None-Match" in headers) or real(url, headers, timeout)
        real.faults.clear()
        self.assertEqual((run(e)[0], True in asked), (0, False), e.lines)

    def test_a_bad_copy_from_before_is_asked_for_again(self):
        """Nothing but "not modified" and still not usable: the copy in the cache is what is bad."""
        whole, asked = feed(game(*A), game(*B)), []

        def site(url, headers, timeout):
            if url.endswith("/robots.txt"):
                return 404, {}, b""
            asked.append(headers.get("If-None-Match"))
            return (304, {}, b"") if asked[-1] else (200, {"etag": '"v1"'}, whole.encode())

        e = Env({}, filters={}, source=source())
        cache = es.Fetcher(os.path.join(e.tmp.name, "cache"), "ua")
        cache._save(FEED, {"url": FEED, "fetched": 1, "etag": '"v1"', "last_modified": ""}, whole[:200].encode())
        e.web = site
        self.assertEqual([e.run()[0] for _n in range(2)], [1, 0], e.lines)
        self.assertEqual(asked, ['"v1"', None])

    def test_an_answer_that_breaks_the_parser_is_asked_for_again(self):
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", feed(game("a", "One", "20261210T190000Z", "20261210T200000Z"))]])
        with mock.patch.dict(es.ADAPTERS, ics_feed=lambda src, ctx: [ctx.fetcher.get(FEED)][5]):
            self.assertEqual(run(e)[0], 1)
        self.assertTrue(any("bug: IndexError" in t for _l, t in e.lines), e.lines)
        asked, real = [], e.web
        e.web = lambda url, headers, timeout: asked.append(headers) or real(url, headers, timeout)
        self.assertEqual(run(e, advance_h=30)[0], 0)
        self.assertFalse([h for h in asked if "If-None-Match" in h])

    def test_a_damaged_cache_is_no_cache(self):
        tmp = tempfile.mkdtemp(dir=BASE.name)
        web = Web({"https://x.test/p": "hello"})
        f = es.Fetcher(tmp, "ua", transport=web, sleep=lambda s: None)
        for meta in ("[]", '"x"', "{", "", '{"fetched": "soon"}', '{"fetched": null}', '{"fetched": 9e99}',
                     '{"fetched": Infinity}', '{"fetched": NaN}'):
            self.assertEqual(f.get("https://x.test/p", max_age=3600), "hello")
            n = len(web.calls)
            with open(f._paths("https://x.test/p")[0], "w") as out:
                out.write(meta)
            self.assertEqual(f.get("https://x.test/p", max_age=3600), "hello", meta)
            self.assertEqual(len(web.calls), n + 1, meta)
        for name in ("again", "size", "said"):              # these are only looked at when the page is asked for again
            with open(f._paths("https://x.test/p")[0], "w") as out:
                json.dump({"fetched": 1, "etag": '"1"', name: "soon"}, out)
            self.assertEqual(f._load("https://x.test/p"), (None, None), name)
            self.assertEqual(f.get("https://x.test/p"), "hello")
            f.forget(but_known=True)


class TestFeedWithoutItsEnd(unittest.TestCase):
    """END:VCALENDAR is missing: a feed that never has it is read, a feed that ends inside an entry is not."""
    WHOLE = feed(game(*A), game(*B), game(*C)).replace("END:VCALENDAR\r\n", "")

    def test_it_is_read_and_deletes_nothing(self):
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", self.WHOLE]])
        self.assertEqual(len(e.dav.items), 3)
        self.assertTrue(any("no_calendar_end" in t and "events=3" in t for t in e.levels("info")), e.lines)
        asked, real = [], e.web
        e.web = lambda url, headers, timeout: asked.append("If-None-Match" in headers) or real(url, headers, timeout)
        real.pages[0][1] = feed(game(*A)).replace("END:VCALENDAR\r\n", "")       # cut off, or two games are off: who knows
        rc, c = run(e)
        self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0, 0, 3))
        self.assertTrue(any("mirror_delete_held" in t and "source s: its feed has no END:VCALENDAR" in t
                            for t in e.levels("info")), e.lines)
        run(e)
        self.assertFalse(asked[-1])                                            # another body than before: not "has it changed?"
        real.pages[0][1] = feed(game(*A), game(*B))
        self.assertEqual(run(e)[1]["deleted"], 1)

    def test_it_is_not_read_in_full_every_time(self):
        """A site that never sends the end is asked "has it changed?" from the third time on; the deletes wait."""
        end, asked = "END:VCALENDAR\r\n", []
        e = world("ics_feed", {"feed_url": FEED}, [["schedule", self.WHOLE]])
        real, sent = e.web, [None]

        def site(url, headers, timeout):
            if url.endswith("/robots.txt"):
                return real(url, headers, timeout)
            asked.append("If-None-Match" in headers)
            status, _rh, body = real(url, headers, timeout)
            tag = '"%d"' % len(body.replace(end.encode(), b""))      # as a site that cuts: the ETag of the whole feed
            sent[0] = 304 if headers.get("If-None-Match") == tag else status
            return (304, {}, b"") if sent[0] == 304 else (status, {"etag": tag}, body)

        def runs(n, advance_h=30):
            asked.clear()
            for _n in range(n):
                rc, c = run(e, advance_h=advance_h)
                self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0, 0, 3), e.lines)
                self.assertTrue(any("no_calendar_end" in t for t in e.levels("info")), e.lines)
            return list(asked)

        e.web = site
        self.assertEqual(runs(4), [True, False, True, True])         # another ETag than in world(), then the same
        real.pages[0][1] = feed(game(*A), game(*B)).replace(end, "")
        self.assertEqual(runs(4), [True, False, True, True])         # another body: in full once more
        self.assertTrue(any("mirror_delete_held" in t for t in e.levels("info")), e.lines)
        real.pages[0][1] = feed(game(*A), game(*B))                  # it was cut each time, and the ETag is the same
        self.assertEqual(runs(1), [True])
        self.assertEqual(runs(1, 24 * 7), [True])                    # after a week it is asked for in full
        asked.clear()
        rc, c = run(e, advance_h=30)
        self.assertEqual((rc, c["deleted"], asked), (0, 1, [False]), e.lines)

    def test_cut_now_and_then(self):
        """Cut, whole, cut in the same place: each time it is asked for in full."""
        web, tags = Web({FEED: self.WHOLE}), []

        def site(url, headers, timeout):
            if url == FEED:
                tags.append(headers.get("If-None-Match"))
            status, _rh, body = web(url, headers, timeout)
            return status, {"etag": '"v"'}, body

        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", transport=site, sleep=lambda s: None)
        other = self.WHOLE.replace("GAME", "MATCH")
        for body in (self.WHOLE, self.WHOLE + "END:VCALENDAR\r\n", self.WHOLE, self.WHOLE, self.WHOLE, other, other):
            web.pages[FEED] = body
            f.used.clear()
            es.try_source("ics_feed", {"feed_url": FEED}, f, es.ZoneInfo("America/New_York"), TODAY)
        self.assertEqual(tags, [None, None, '"v"', None, '"v"', None, None])

    def test_discover_asks_for_it_once(self):
        web = Web({FEED: self.WHOLE})
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", transport=web, sleep=lambda s: None)
        f.min_age = 3600
        for _n in range(2):
            self.assertEqual(es.try_source("ics_feed", {"feed_url": FEED}, f, es.ZoneInfo("America/New_York"), TODAY)[0], 3)
        self.assertEqual(sum(FEED in str(c) for c in web.calls), 1)

    def test_cut_inside_an_entry(self):
        for n in range(len(self.WHOLE)):
            text = self.WHOLE[:n]
            try:
                events, whole = es.ics_components(text)
            except es.SourceError:
                continue
            self.assertFalse(whole)
            self.assertTrue(text.rstrip().endswith("END:VEVENT"), text[-60:])
            self.assertEqual(len(events), text.count("END:VEVENT"))
        for text in ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n", self.WHOLE + "BEG", self.WHOLE + self.WHOLE):
            with self.assertRaisesRegex(es.SourceError, "cut off"):
                es.ics_components(text)
        for rest in ("\r\n \r\n", "END:VCAL"):
            events, whole = es.ics_components(self.WHOLE + rest)
            self.assertEqual((len(events), whole), (3, False))


class TestCharacterSet(unittest.TestCase):
    """The Content-Type header counts when the text is no UTF-8 and does not name its set itself."""

    def title(self, raw, content_type):
        f = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "ua", sleep=lambda s: None,
                       transport=lambda url, headers, timeout: (404, {}, b"") if url.endswith("robots.txt") else
                       (200, {"content-type": content_type}, raw))
        first = f.get("https://x.test/p")
        self.assertEqual(f.get("https://x.test/p", max_age=3600), first)       # the same from the cache
        return first

    def test_header(self):
        word = "Caf\u00e9 \u2013 \u017bal"
        for raw, header, want in (
                ("Caf\u00e9".encode("latin-1"), "text/calendar; charset=ISO-8859-1", "Caf\u00e9"),
                ("\u201cCaf\u00e9\u201d".encode("cp1252"), 'text/calendar; charset="iso-8859-1"', "\u201cCaf\u00e9\u201d"),
                ("\u017bal".encode("iso-8859-2"), "text/calendar;charset=iso-8859-2", "\u017bal"),
                ("\u041c\u0438\u0440".encode("koi8-r"), "text/plain; charset=KOI8-R", "\u041c\u0438\u0440"),
                (word.encode(), "text/calendar; charset=iso-8859-1", word),                 # the header is wrong
                (word.encode("utf-16"), "text/calendar; charset=iso-8859-1", word),
                ('<?xml version="1.0" encoding="iso-8859-2"?><a>\u017bal</a>'.encode("iso-8859-2"), "text/xml; charset=iso-8859-1",
                 '<?xml version="1.0" encoding="iso-8859-2"?><a>\u017bal</a>'),
                ("Caf\u00e9".encode("latin-1"), "text/calendar; charset=iso-8859-12", "Caf\ufffd"),
                ("Caf\u00e9".encode("latin-1"), "text/calendar", "Caf\ufffd")):
            self.assertEqual(self.title(raw, header).lstrip("\ufeff"), want, header)

    def test_one_damaged_letter_does_not_make_the_header_right(self):
        text = "Caf\u00e9 M\u00fcnster \u2013 Lesung"
        for raw, want in ((text.encode() + b" \xa0", text + " \ufffd"), ((text + " \u00e9").encode()[:-1], text + " \ufffd"),
                          ("Caf\u00e9".encode() + b" \xe9", "Caf\u00e9 \ufffd"), (text.encode("cp1252"), text),
                          ("Caf\u00e9 M\u00fcnster".encode("latin-1"), "Caf\u00e9 M\u00fcnster")):
            self.assertEqual(self.title(raw, "text/calendar; charset=ISO-8859-1"), want)


class RawServer:
    """A server on a socket that sends prepared bytes and closes; pause: seconds between single bytes."""

    def __init__(self, raw, pause=0):
        self.raw, self.pause, self.asked = raw, pause, 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = "http://127.0.0.1:%d/feed" % self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        with contextlib.suppress(OSError):
            while True:
                conn, _addr = self.sock.accept()
                with conn, contextlib.suppress(OSError):
                    asked = conn.recv(65536)
                    if b"GET /robots.txt" in asked:
                        conn.sendall(b"HTTP/1.1 404 No\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        continue
                    self.asked += 1
                    if self.pause:
                        head, _sep, rest = self.raw.partition(b"\r\n\r\n")
                        conn.sendall(head + b"\r\n\r\n")
                        for n in range(len(rest)):
                            conn.sendall(rest[n:n + 1])
                            time.sleep(self.pause)
                    else:
                        conn.sendall(self.raw)


class TestTransport(unittest.TestCase):
    """Answers that end early, never end or are too big, over a real socket."""

    def fetch(self, raw, pause=0, tries=1):
        self.tmp = tempfile.mkdtemp(dir=BASE.name)
        srv = RawServer(raw, pause)
        self.addCleanup(srv.sock.close)
        f = es.Fetcher(self.tmp, "ua", min_delay=0, allow_private=["127.0.0.1"], sleep=lambda s: None)
        try:
            return f.get(srv.url)
        finally:
            self.assertEqual(srv.asked, tries)

    def test_whole_answers(self):
        self.assertEqual(self.fetch(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"), "hello")
        self.assertEqual(self.fetch(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"), "hello")
        self.assertEqual(self.fetch(b"HTTP/1.0 200 OK\r\n\r\nhello"), "hello")
        self.assertEqual(self.fetch(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"), "")
        self.assertEqual(len(self.fetch(b"HTTP/1.1 200 OK\r\nContent-Length: 200000\r\n\r\n" + b"x" * 200000)), 200000)

    def test_an_answer_that_ends_early_is_no_answer(self):
        for raw in (b"HTTP/1.1 200 OK\r\nETag: \"1\"\r\nContent-Length: 50\r\n\r\nhello",
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n50\r\nhello",
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n"):
            with self.subTest(raw=raw), self.assertRaises(es.FetchError):
                self.fetch(raw, tries=3)
            self.assertFalse([n for n in os.listdir(self.tmp) if n.endswith(".body")], "half an answer was kept")

    def test_too_big_or_too_slow_is_asked_for_once(self):
        with mock.patch.object(es, "ANSWER_MAX_BYTES", 100_000), self.assertRaises(es.FetchError) as cm:
            self.fetch(b"HTTP/1.1 200 OK\r\nContent-Length: 200000\r\n\r\n" + b"x" * 200000)
        self.assertIn("answer over", str(cm.exception))
        t0 = time.monotonic()
        with mock.patch.object(es, "ANSWER_MAX_S", 0.3), self.assertRaises(es.FetchError) as cm:
            self.fetch(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n" + b"x" * 1000, pause=0.02)
        self.assertIn("not finished", str(cm.exception))
        self.assertLess(time.monotonic() - t0, 5)


class TestServerRefuses(unittest.TestCase):
    """The CalDAV server fails in the middle of the writes."""

    def env(self, *games):
        e = Env({FEED: feed(*(game(*g) for g in games))}, filters={}, mirror_delete=True, source=source())
        run(e)
        return e

    def refuse(self, e, answer, after=0, method="PUT"):
        """From the write number after + 1 on the server gives this answer (or raises it)."""
        real, seen = e.client.transport, []

        def transport(m, url, headers, body, timeout):
            if m == method:
                seen.append(url)
                if len(seen) > after:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer, {}, b""
            return real(m, url, headers, body, timeout)

        e.client.transport = transport
        return seen, real

    def test_a_refused_write_deletes_nothing(self):
        """The game got a new id: the new entry is refused, so the old one has to stay."""
        for status in (500, 507, 413, 412):
            e = self.env(A, B)
            e.web.pages[FEED] = feed(game("moved@example.org", *A[1:2], "20261220T020000Z", "20261220T033000Z"), game(*B))
            _seen, real = self.refuse(e, status)
            rc, c = run(e)
            self.assertEqual((rc, c["deleted"], len(e.dav.items)), (0 if status == 412 else 1, 0, 2), e.lines)
            self.assertTrue(any("mirror_delete_held" in t and "not every write" in t for t in e.levels("info")), e.lines)
            e.client.transport = real
            rc, c = run(e)
            self.assertEqual((rc, c["added"], c["deleted"], len(e.dav.items)), (0, 1, 1, 2), e.lines)

    def test_the_other_entries_are_written(self):
        e = Env({FEED: feed(game(*A), game(*B), game(*C))}, filters={}, source=source())
        real = e.client.transport
        e.client.transport = lambda m, url, h, body, t: (507, {}, b"") if m == "PUT" and b"C at A" in body else real(m, url, h, body, t)
        rc, c = run(e)
        self.assertEqual((rc, c["added"], c["write_errors"], len(e.dav.items)), (1, 2, 1, 2))
        e.client.transport = real
        rc, c = run(e)
        self.assertEqual((rc, c["added"], c["unchanged"]), (0, 1, 2))

    def test_rights_lost_in_the_middle(self):
        e = Env({FEED: feed(game(*A), game(*B), game(*C))}, filters={}, source=source())
        _seen, real = self.refuse(e, 403, after=1)
        rc, _c = run(e)
        self.assertEqual((rc, len(e.dav.items)), (2, 1))
        self.assertTrue(any("caldav_auth" in t for t in e.levels("crit")))
        e.client.transport = real
        rc, c = run(e)
        self.assertEqual((rc, c["added"], c["unchanged"]), (0, 2, 1))

    def test_a_server_that_is_gone_is_not_waited_for_200_times(self):
        games = [("g%d@x" % n, "GAME %d" % n, "202612%dT020000Z" % (10 + n), "202612%dT033000Z" % (10 + n)) for n in range(9)]
        e = Env({FEED: feed(*(game(*g) for g in games))}, filters={}, source=source())
        seen, real = self.refuse(e, es.DavUnreachable("timed out"), after=2)
        rc, c = run(e)
        self.assertEqual((rc, c["added"], c["write_errors"], len(seen)), (1, 2, 3, 5))
        self.assertTrue(any("caldav_gone" in t and "left=4" in t for t in e.levels("warn")), e.lines)

    def test_a_server_that_answers_now_and_then_gets_every_write(self):
        games = [("g%d@x" % n, "GAME %d" % n, "202612%dT020000Z" % (10 + n), "202612%dT033000Z" % (10 + n)) for n in range(9)]
        e = Env({FEED: feed(*(game(*g) for g in games))}, filters={}, source=source())
        real, seen = e.client.transport, []

        def transport(m, *rest):
            if m == "PUT":
                seen.append(m)
                if len(seen) % 3:              # two of three get no answer
                    raise es.DavUnreachable("timed out")
            return real(m, *rest)

        e.client.transport = transport
        _rc, c = run(e)
        self.assertEqual((len(seen), c["added"], c["write_errors"]), (9, 3, 6))
        self.assertFalse([t for t in e.levels("warn") if "caldav_gone" in t])
        e.client.transport = real
        rc, c = run(e)
        self.assertEqual((rc, len(e.dav.items)), (0, 9))

    def test_an_error_page_that_breaks_off(self):
        """The body of an error answer cannot be read: the status counts, the run goes on."""
        srv = RawServer(b"HTTP/1.1 500 No\r\nContent-Length: 500\r\n\r\nhalf")
        self.addCleanup(srv.sock.close)
        self.assertEqual(es.http_transport("PUT", srv.url, {}, b"x", 5)[::2], (500, b""))

    def test_no_answer_is_told_from_a_refusal(self):
        """The real transport, or caldav_gone would never happen."""
        with socket.create_server(("127.0.0.1", 0)) as sock:
            port = sock.getsockname()[1]
        with self.assertRaises(es.DavUnreachable) as cm:                       # nobody listens there any more
            es.http_transport("PUT", "http://127.0.0.1:%d/x" % port, {}, b"", 2)
        self.assertIn("http://127.0.0.1:%d unreachable" % port, str(cm.exception))
        srv = RawServer(b"")                                                   # closes without a word
        self.addCleanup(srv.sock.close)
        with self.assertRaises(es.DavUnreachable):
            es.http_transport("PUT", srv.url, {}, b"", 2)


class TestStateFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=BASE.name)
        self.state = os.path.join(self.tmp, "state.json")
        self.conf = os.path.join(self.tmp, "c.toml")
        self.dav, self.web = Dav(), Web({FEED: feed(game(*A), game(*B))})
        with open(self.conf, "w") as f:
            f.write('[global]\ncaldav_url = "http://127.0.0.1:5232"\ncaldav_user = "towncal"\nstate_dir = %s\nmin_delay = 0\n'
                    '[[calendar]]\nname = "c"\ncollection = "%s"\ndisplay_name = "C"\ntimezone = "America/New_York"\n'
                    'horizon_days = 3000\npast_days = 3660\n'
                    '[[calendar.source]]\nid = "team"\nname = "T"\ntype = "ics_feed"\nfeed_url = "%s"\n' % (
                        json.dumps(self.tmp), COLL, FEED))
        self.assertEqual(self.main("provision")[0], 0)
        self.assertEqual(self.main("run")[0], 0)

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(out):
            rc = es.main(["--config", self.conf, *argv], transport=self.web, dav_transport=self.dav,
                         environ={"TOWNCAL_PASSWORD": PASSWORD}, log_handlers=[])
        return rc, out.getvalue()

    def saved(self):
        with open(self.state) as f:
            return json.load(f)

    def test_a_damaged_state_file_stops_no_run(self):
        """Whatever is in it: the run goes on, says so once, writes a good one, and the calendar is as before."""
        good = self.saved()
        before = dict(self.dav.items)
        self.assertEqual(len(before), 2)

        def changed(**kw):
            return json.dumps({**good, **kw})

        c = good["calendars"]["c"]
        for text in ("", "{", json.dumps(good)[:100], "[]", "null", '"x"', "7", "\ufffd\x00", "[" * 100000, changed(calendars=[]),
                     changed(calendars=None), changed(hosts=[1]), changed(hosts={"feeds.example.org": 5}), changed(calendars={"c": 3}),
                     changed(hosts={"feeds.example.org": {"blocked_until": "soon"}}), changed(calendars={"c": {"sources": []}}),
                     changed(calendars={"c": {**c, "sources": {"team": None}}}), changed(calendars={"c": {**c, "caldav_failures": "2"}}),
                     *(changed(calendars={"c": {**c, "sources": {"team": {**c["sources"]["team"], k: v}}}})
                       for k in ("failures", "next_try", "last_seen", "drop_since", "drop_runs") for v in (None, "9", [1], True))):
            with self.subTest(text=text[:200]):
                with open(self.state, "w") as f:
                    f.write(text)
                self.assertEqual(self.main("status")[0], 0)
                rc, err = self.main("run")
                self.assertEqual((rc, err.count("state_damaged")), (0, 1), err)
                self.assertEqual(self.dav.items, before)
                rc, err = self.main("run")
                self.assertEqual((rc, err.count("state_damaged")), (0, 0), err)

    def test_the_state_of_an_older_version(self):
        """What 0.1.0 wrote: no drop_* keys, nothing of the hosts."""
        with open(self.state, "w") as f:
            json.dump({"version": 1, "calendars": {"c": {"last_attempt": "2026-01-01T00:00:00Z", "sources": {
                "team": {"failures": 0, "last_seen": 2, "last_ok": "2026-01-01T00:00:00Z"}}}}, "hosts": {}}, f)
        rc, err = self.main("run")
        self.assertEqual((rc, "state_damaged" in err, "added=0" in err), (0, False, True), err)

    def test_the_state_is_read_under_the_lock(self):
        """A run that ends between the start of this one and its lock: what it wrote must not be lost."""
        real = es.run_lock

        @contextlib.contextmanager
        def lock(path):
            data = self.saved()
            data["calendars"]["c"]["sources"]["team"]["failures"] = 7
            data["hosts"]["other.example.org"] = {"blocked_until": time.time() + 9999}
            with open(self.state, "w") as f:
                json.dump(data, f)
            with real(path):
                yield

        with mock.patch.object(es, "run_lock", lock):
            rc, err = self.main("run")
        self.assertIn("after_failures=7", err)
        self.assertIn("other.example.org", self.saved()["hosts"])



class TestTwoRuns(unittest.TestCase):
    """Real processes that start at the same time, as two cron lines or a run by hand would."""

    def setUp(self):
        test, self.go, self.asked = self, threading.Event(), threading.Semaphore(0)
        self.feeds, self.dir = 0, tempfile.mkdtemp(dir=BASE.name)
        day = time.strftime("%Y%m%d", time.localtime(time.time() + 9 * 86400))
        body = feed(*(game("g%d" % n, "Game %d" % n, day + "T190000Z", day + "T200000Z") for n in range(3))).encode()

        class Slow(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/robots.txt":
                    return self.send_error(404)
                test.feeds += 1
                test.asked.release()
                test.go.wait(60)                     # the site takes its time
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                with contextlib.suppress(OSError):   # the reader was killed
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(self.go.set)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with open(self.dir + "/c.toml", "w") as f:
            f.write('[global]\nstate_dir = "%s/state"\nallow_private_hosts = ["127.0.0.1"]\nmin_delay = 0\n[[calendar]]\nname = "town"\n'
                    'display_name = "Town"\ntimezone = "UTC"\nfile = "%s/town.ics"\n[[calendar.source]]\nid = "team"\n'
                    'type = "ics_feed"\nfeed_url = "http://127.0.0.1:%d/a.ics"\n' % (self.dir, self.dir, srv.server_port))

    def start(self):
        p = subprocess.Popen([sys.executable, es.__file__, "--config", self.dir + "/c.toml", "run"], text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def events(self):
        with open(self.dir + "/town.ics", encoding="utf-8") as f:
            return len(es.ics_components(f.read())[0])

    def test_only_one_works(self):
        first = self.start()
        self.assertTrue(self.asked.acquire(timeout=30))
        for p in [self.start() for _n in range(3)]:
            _out, err = p.communicate(timeout=30)
            self.assertEqual((p.returncode, "busy" in err), (0, True), err)
        self.go.set()
        out, err = first.communicate(timeout=30)
        self.assertEqual((first.returncode, out.count("ADD "), self.feeds, self.events()), (0, 3, 1, 3), err)

    def test_a_run_that_was_killed_holds_nothing_up(self):
        first = self.start()
        self.assertTrue(self.asked.acquire(timeout=30))
        first.kill()
        first.communicate(timeout=30)
        self.go.set()
        second = self.start()
        out, err = second.communicate(timeout=30)
        self.assertEqual((second.returncode, out.count("ADD "), self.events()), (0, 3, 3), err)


if __name__ == "__main__":
    unittest.main()
