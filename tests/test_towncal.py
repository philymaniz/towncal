# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for towncal. Standard library only, no network.

Run:  python3 -m unittest discover -s tests
Sources are served by a fake transport with pages in the shapes the real sites use (CivicPlus list
HTML, JSON-LD event pages + sitemap, The Events Calendar REST JSON, LibraryCalendar JSON), filled
with made-up towns, places and events; CalDAV is an in-memory server behind the real CalDAV client
(XML, ETags, If-Match, auth). tests/test_radicale_integration.py repeats a run against a real
Radicale when the radicale package is installed.
"""
import base64
import datetime as dt
import html
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import types
import time
import unittest
import unittest.mock
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import towncal as es  # noqa: E402

TZ = ZoneInfo("America/New_York")
TODAY = dt.date(2026, 12, 8)
COLL = "/towncal/exampleton-events/"
PASSWORD = "s3cret-test-password"
BASE = tempfile.TemporaryDirectory()


# ---------------------------------------------------------------------------------------------
# source page builders (the shapes of the real formats; every name and place is made up)
def ld_page(name, start, end, desc="", status=None, venue="Exampleton Town Park ",
            address="100 Main Street, Exampleton, ST 00000, USA"):
    ld = {"@context": "https://schema.org", "@type": "Event", "name": name, "startDate": start,
          "endDate": end, "description": desc,
          "location": {"@type": "Place", "name": venue, "address": address},
          "offers": {"@type": "AggregateOffer", "lowPrice": "150", "highPrice": "300"}}
    if status:
        ld["eventStatus"] = "https://schema.org/" + status
    return '<html><head><script type="application/ld+json">%s</script></head><body></body></html>' % json.dumps(ld)


def sitemap(pages):
    body = "".join("<url><loc>%s</loc><lastmod>%s</lastmod></url>" % (u, lm) for u, lm in pages)
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/'
            'sitemap/0.9">%s</urlset>' % body)


def cp_li(eid, title, datetext, venue="Exampleton Town Park"):
    return ('<li><h3><a id="eventTitle_%s" href="/Calendar.aspx?EID=%s"><span>%s</span></a></h3>'
            '<div class="date">%s</div><div class="hidden" itemscope itemtype="http://schema.org/Event">'
            '<span itemprop="name">%s</span><span itemprop="location" itemscope><span itemprop="address">'
            '<span itemprop="streetAddress">%s</span><span itemprop="addressLocality">Exampleton</span>'
            '<span itemprop="addressRegion">ST</span><span itemprop="postalCode">00000</span></span></span>'
            '</div></li>') % (eid, eid, html.escape(title), datetext.replace(" ", "&nbsp;"), html.escape(title), venue)


def cp_page(blocks):
    """blocks: {cid: [li, ...]}"""
    out = ['<div class="calendars">']
    for cid, lis in blocks.items():
        out.append('<div id="CID%s" class="calendar"><h2 class="title">Cal %s</h2><ol>%s</ol></div>'
                   % (cid, cid, "".join(lis)))
    out.append("</div>")
    return "".join(out)


def lib_event(id_, title, start, end, ptype="Family Events", reg=False):
    return {"id": id_, "title": title, "url": "https://library.example.org/event/%s" % id_,
            "start_date": start, "end_date": end, "timezone": "America/New_York",
            "branch": {"1": "Exampleton Public Library"}, "room": {}, "offsite_address": None,
            "program_type": {"5": ptype} if ptype else None, "age_group": {"2": "Children"},
            "registration_enabled": reg, "registration_start": "2026-11-20T09:00:00",
            "registration_end": None, "description": "<p>Fun for all.</p>", "public": True,
            "moderation_state": "published"}


def tribe(events):
    return json.dumps({"events": events, "total": len(events), "next_rest_url": None})


def tribe_event(id_, title, start, end, all_day=False, desc=""):
    return {"id": id_, "title": title, "description": desc, "all_day": all_day, "start_date": start,
            "end_date": end, "cost": "Free", "url": "https://chamber.example.com/event/%s/" % id_,
            "website": "", "venue": {"venue": "Main Street", "address": "Main Street",
                                     "city": "Exampleton", "state": "ST", "zip": "00000"},
            "organizer": [{"organizer": "Exampleton Chamber of Commerce"}], "categories": []}


ME = "https://events.example.org/events/"
HF = ME + "exampleton-holiday-festival-december-12th-december-13th"
SITEMAP = "https://events.example.org/event-pages-sitemap.xml"
LIBFEED = "https://library.example.org/events/feed/json"


def base_web():
    """URL -> body of a normal day: the Holiday Festival at the organizer and the town."""
    return {
        SITEMAP: sitemap([(HF, "2026-01-31")]),
        HF: ld_page("Exampleton Holiday Festival | December 12th & December 13th ",
                     "2026-12-12T15:00:00-05:00", "2026-12-13T20:00:00-05:00",
                     "Join us December 12th & 13th, 3pm - 8pm! Vendor fee is for full weekend."),
        "TOWN-12-2026": cp_page({
            25: [cp_li(101, "Town Holiday Festival", "December 12, 2026, 3:00 PM - 8:00 PM"),
                 cp_li(102, "Town Holiday Festival", "December 13, 2026, 3:00 PM - 8:00 PM")],
            24: [cp_li(103, "Board of Trustees Meeting", "December 16, 2026, 7:00 PM")],
            22: [cp_li(104, "Christmas Day", "December 25, 2026, All Day")]}),
        LIBFEED: json.dumps([
            lib_event(1, "Winter Story Time", "2026-12-19T14:00:00", "2026-12-19T15:00:00"),
            lib_event(2, "Tax Help", "2026-12-20T10:00:00", "2026-12-20T11:00:00", ptype="Adult Services")]),
        "CHAMBER": tribe([]),
    }


ROBOTS = {"www.example.org": "User-agent: *\nDisallow: /RSS.aspx\nDisallow: /iCalendar.aspx\nCrawl-delay: 10\n"}


class Web:
    """Fake HTTP transport for the Fetcher. pages: url or alias -> body | int status | Exception."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers)))
        p = urllib_parse(url)
        if p.path == "/robots.txt":
            body = ROBOTS.get(p.netloc)
            return (200, {}, body.encode()) if body is not None else (404, {}, b"")
        key = url
        m = re.search(r"Calendar\.aspx\?CID=[\d,]+&view=list&month=(\d+)&year=(\d+)", url)
        if m:
            key = "TOWN-%s-%s" % (m.group(1), m.group(2))
            if key not in self.pages:
                return 200, {}, cp_page({25: []}).encode()
        if "tribe/events" in url:
            key = "CHAMBER"
        v = self.pages.get(key, 404)
        if isinstance(v, Exception):
            raise v
        if isinstance(v, int):
            return v, {}, b""
        return 200, {"etag": '"%d"' % hash(v)}, v if isinstance(v, bytes) else v.encode()


def urllib_parse(u):
    import urllib.parse
    return urllib.parse.urlsplit(u)


# ---------------------------------------------------------------------------------------------
# in-memory CalDAV server at the HTTP level
class Dav:
    """One calendar. tests/fake_machines.py puts it behind a real socket."""

    def __init__(self, collection=COLL):
        self.collection = collection
        self.items = {}          # href -> (etag, text)
        self.coll = None         # dict of props or None
        self.down = False
        self.password = PASSWORD
        self.log = []
        self.n = 0

    def __call__(self, method, url, headers, body, timeout):
        if self.down:
            raise es.DavError("CalDAV unreachable: [Errno 61] Connection refused")
        path = url.split("127.0.0.1:5232", 1)[1]
        self.log.append((method, path))
        if headers.get("Authorization") != "Basic " + base64.b64encode(("towncal:" + self.password).encode()).decode():
            return 401, {}, b""
        body = (body or b"").decode()
        if method == "PROPFIND":
            if path != self.collection or self.coll is None:
                return 404, {}, b""
            c = self.coll
            x = ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
                 'xmlns:a="http://apple.com/ns/ical/"><d:response><d:href>%s</d:href><d:propstat><d:prop>'
                 '<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>%s</d:displayname>'
                 '<c:calendar-description>%s</c:calendar-description><a:calendar-color>%s</a:calendar-color>'
                 '</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>') % (
                path, html.escape(c["displayname"]), html.escape(c["description"]), c["color"])
            return 207, {}, x.encode()
        if method in ("MKCALENDAR", "PROPPATCH"):
            if method == "MKCALENDAR" and self.coll is not None:
                return 405, {}, b""
            self.coll = {k: html.unescape(re.search(r"<%s>(.*?)</" % t, body, re.S).group(1)) for k, t in (
                ("displayname", "d:displayname"), ("description", "c:calendar-description"),
                ("color", "a:calendar-color"))}
            self.tz_set = "calendar-timezone" in body or method == "PROPPATCH"
            return (201 if method == "MKCALENDAR" else 207), {}, b"<x/>"
        if method == "REPORT":
            if self.coll is None:
                return 404, {}, b""
            rs = "".join('<d:response><d:href>%s</d:href><d:propstat><d:prop><d:getetag>%s</d:getetag>'
                         '<c:calendar-data>%s</c:calendar-data></d:prop><d:status>HTTP/1.1 200 OK</d:status>'
                         '</d:propstat></d:response>' % (h, html.escape(e), html.escape(t))
                         for h, (e, t) in self.items.items())
            return 207, {}, ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:'
                             'ns:caldav">%s</d:multistatus>' % rs).encode()
        if method == "PUT":
            assert path.startswith(self.collection), path
            cur = self.items.get(path)
            if headers.get("If-None-Match") == "*" and cur:
                return 412, {}, b""
            if "If-Match" in headers and (not cur or cur[0] != headers["If-Match"]):
                return 412, {}, b""
            self.n += 1
            et = '"e%d"' % self.n
            self.items[path] = (et, body)
            return (204 if cur else 201), {"etag": et}, b""
        if method == "DELETE":           # mirror_delete only
            assert path.startswith(self.collection), path
            cur = self.items.get(path)
            if not cur:
                return 404, {}, b""
            if headers.get("If-Match") != cur[0]:
                return 412, {}, b""
            del self.items[path]
            return 204, {}, b""
        raise AssertionError("unexpected method %s" % method)

    def get(self, uid_part):
        for h, (e, t) in self.items.items():
            if uid_part in t:
                return t
        return None

    def summaries(self):
        out = []
        for _h, (_e, t) in sorted(self.items.items()):
            t = re.sub(r"\r\n[ \t]", "", t).split("BEGIN:VEVENT", 1)[1]
            out.append((re.search(r"DTSTART[^:]*:(\S+)", t).group(1), re.search(r"SUMMARY:(.*)", t).group(1).strip()))
        return sorted(out)


# ---------------------------------------------------------------------------------------------
def config(**cal_over):
    cal = {
        "name": "exampleton-events", "collection": COLL, "display_name": "Exampleton Events",
        "description": "Automatically synchronized community events.", "color": "#2E7D32FF",
        "timezone": "America/New_York", "match_threshold": 0.6, "max_changes_per_run": 60,
        "max_initial_import": 200, "rain_date_pattern": r"(?i)\s*[-:]?\s*\brain date\b.*$",
        "filters": {"exclude_title": [r"(?i)\bmeeting\b", r"(?i)\btax\b"], "include_title": [],
                    "exclude_category": ["(?i)meeting", "(?i)holiday"]},
        "source": [
            {"id": "festivals", "name": "Exampleton Festivals (organizer)", "type": "jsonld_sitemap",
             "priority": 30, "sitemap_url": SITEMAP,
             "organizer": "Exampleton Festivals", "use_offers": False, "use_description": False},
            {"id": "library", "name": "Exampleton Public Library", "type": "librarycalendar_json", "priority": 20,
             "feed_url": LIBFEED, "venue": "Exampleton Public Library",
             "address": "1 Library Lane, Exampleton, ST 00000", "organizer": "Exampleton Public Library",
             "include_program_types": ["Family Events", "Performances", "Films", "Lecture"]},
            {"id": "chamber", "name": "Exampleton Chamber of Commerce", "type": "tribe_events", "priority": 20,
             "base_url": "https://chamber.example.com", "allow_empty": True, "exclude_title": ["^Chamber "]},
            {"id": "town", "name": "Town of Exampleton", "type": "civicplus_calendar", "priority": 10,
             "base_url": "https://www.example.org", "organizer": "Town of Exampleton", "months_ahead": 2,
             "detail_pages": False, "categories": {"23": "Concerts", "25": "Town Events",
                                                   "26": "Main Calendar", "28": "Recreation"}},
        ]}
    cal.update(cal_over)
    return {"global": {"caldav_url": "http://127.0.0.1:5232", "caldav_user": "towncal",
                       "password_file": "x", "state_dir": "x", "user_agent": "towncal/test",
                       "source_alert_after": 4, "caldav_alert_after": 2}, "calendar": [cal]}


class Capture(logging.Handler):
    """Stands in for the syslog handler: records what would be sent."""

    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


class Clock:
    def __init__(self):
        self.t = dt.datetime(2026, 12, 8, 12, tzinfo=TZ).timestamp()

    def __call__(self):
        return self.t


class Env:
    """One test world: web pages, CalDAV server, state dir, clock."""

    def __init__(self, pages=None, provisioned=True, **cal_over):
        self.tmp = types.SimpleNamespace(name=tempfile.mkdtemp(dir=BASE.name))
        self.web = Web(pages if pages is not None else base_web())
        self.dav = Dav()
        self.cfg = config(**cal_over)
        self.cal = self.cfg["calendar"][0]
        self.clock = Clock()
        self.today = TODAY
        self.client = es.CalDAV("http://127.0.0.1:5232", "towncal", PASSWORD, transport=self.dav)
        if provisioned:
            es.provision(self.cal, self.client, lambda *a: None, False)

    def run(self, dry_run=False, force=False, advance_h=6):
        self.clock.t += advance_h * 3600
        state = es.State(os.path.join(self.tmp.name, "state.json"))
        fetcher = es.Fetcher(os.path.join(self.tmp.name, "cache"), "towncal/test", transport=self.web,
                             sleep=lambda s: None, clock=self.clock, host_state=state.data["hosts"], force=force)
        self.syslog = Capture()
        log = es.Logger(dry_run, quiet=True, handlers=[self.syslog])
        args = types.SimpleNamespace(dry_run=dry_run, force=force)
        out = io.StringIO()
        with redirect_stdout(out):
            rc, counts = es.sync_calendar(self.cfg, self.cal, self.client, fetcher, state, log, args,
                                          clock=self.clock, today=self.today)
        if not dry_run:
            state.save()
        self.lines = log.lines
        self.out = out.getvalue()
        self.state = state
        return rc, counts

    def levels(self, level):
        return [t for lv, t in self.lines if lv == level]


# ---------------------------------------------------------------------------------------------
class TestFormats(unittest.TestCase):
    def test_civicplus_dates(self):
        s, e, ad = es.civicplus_parse_date("December&nbsp;12,&nbsp;2026,&nbsp;3:00 PM - 8:00 PM", TZ)
        self.assertEqual((s.hour, e.hour, ad), (15, 20, False))
        d, e, ad = es.civicplus_parse_date("December 25, 2026, All Day", TZ)
        self.assertEqual((d, e, ad), (dt.date(2026, 12, 25), None, True))
        s, e, ad = es.civicplus_parse_date("December 2, 2026, 6:30 PM", TZ)
        self.assertEqual((s.hour, s.minute, e), (18, 30, None))
        d1, d2, ad = es.civicplus_parse_date("June 1, 2027 - June 3, 2027", TZ)
        self.assertEqual(((d2 - d1).days, ad), (2, True))
        with self.assertRaises(ValueError):
            es.civicplus_parse_date("sometime soon", TZ)

    def test_time_ranges(self):
        self.assertEqual(es.find_time_ranges("December 12th & 13th, 3pm - 8pm!"), [(dt.time(15), dt.time(20))])
        self.assertEqual(es.find_time_ranges("open 10:00am-5:00pm"), [(dt.time(10), dt.time(17))])
        self.assertEqual(es.find_time_ranges("12-6pm"), [(dt.time(12), dt.time(18))])
        self.assertEqual(len(es.find_time_ranges("Sat 11am-7pm, Sun 12pm-6pm")), 2)
        self.assertEqual(es.find_time_ranges("Vendor fee is $150"), [])

    def test_detail_page_address(self):
        page = ('<div><span itemprop="address" itemscope><span itemprop="streetAddress">Exampleton Town Park'
                '<br/>100 Main Street</span><br/><span itemprop="addressLocality">Exampleton</span>, '
                '<span itemprop="addressRegion">ST</span> <span itemprop="postalCode">00000</span></span></div>'
                '<div itemprop="description" class="fr-view"><p>Tree lighting at 5.</p></div>\n'
                '<ul itemprop="documents"></ul>')
        self.assertEqual(es.civicplus_detail(page),
                         ("Exampleton Town Park", "100 Main Street, Exampleton, ST 00000", "Tree lighting at 5."))

    def test_title_and_tokens(self):
        self.assertEqual(es.clean_title("FOODIE FESTIVAL "), "Foodie Festival")
        self.assertGreaterEqual(es.similarity("Exampleton Holiday Festival | December 12th",
                                              "Town Holiday Festival"), 0.6)
        self.assertLess(es.similarity("Holiday Festival", "Holiday Concert"), 0.6)

    def test_ical_folding_and_escaping(self):
        e = es.Entry("a" * 32, ["x:1"], "Fair, Food; Fun", dt.date(2027, 5, 1), None, None, "Park, Main St",
                     "Line one\nLine two with a very long text " + "é" * 80, "https://x", "CONFIRMED", [])
        ics = es.to_ical(e, "America/New_York")
        for ln in ics.split("\r\n"):
            self.assertLessEqual(len(ln.encode()), 75, ln)
        self.assertIn("SUMMARY:Fair\\, Food\\; Fun", ics)
        self.assertIn("DTSTART;VALUE=DATE:20270501", ics)
        self.assertIn("DTEND;VALUE=DATE:20270502", ics)
        self.assertNotIn("VALARM", ics)
        self.assertNotIn("VTIMEZONE", ics)          # all-day: no time zone needed
        ex = es.parse_existing(COLL + "a" * 32 + ".ics", '"1"', ics)
        self.assertTrue(ex.managed)
        self.assertEqual((ex.uid, ex.title, ex.day), ("a" * 32, "Fair, Food; Fun", dt.date(2027, 5, 1)))

    def test_guards(self):
        with self.assertRaises(ValueError):
            es.guard_href(COLL, "/towncal/other/" + "a" * 32 + ".ics")
        with self.assertRaises(ValueError):
            es.guard_href(COLL, COLL + "../other.ics")
        with self.assertRaises(ValueError):
            es.item_href(COLL, "not-ours")
        with self.assertRaises(ValueError):
            es.check_collection_path("/towncal/")
        self.assertNotIn(PASSWORD, repr(es.CalDAV("http://h", "u", PASSWORD)))


class TestSync(unittest.TestCase):
    def test_initial_import_and_holiday_festival(self):
        env = Env()
        rc, c = env.run()
        self.assertEqual(rc, 0, env.lines)
        self.assertEqual(env.dav.summaries(), [
            ("20261212T150000", "Exampleton Holiday Festival"),
            ("20261213T150000", "Exampleton Holiday Festival"),
            ("20261219T140000", "Winter Story Time")])
        self.assertEqual((c["added"], c["duplicates"]), (3, 2))
        t = re.sub(r"\r\n[ \t]", "", env.dav.get("20261212T150000"))
        self.assertIn("DTEND;TZID=America/New_York:20261212T200000", t)   # 3-8 PM each day, not 2 days
        self.assertIn("LOCATION:Exampleton Town Park\\, 100 Main Street\\, Exampleton\\, ST 00000", t)
        self.assertIn("Calendar.aspx?EID=101", t)        # both sources named
        self.assertNotIn("$150", t)                      # vendor fees are not admission
        self.assertNotIn("Board of Trustees", str(env.dav.summaries()))
        self.assertNotIn("Christmas Day", str(env.dav.summaries()))
        self.assertNotIn("Tax Help", str(env.dav.summaries()))
        self.assertEqual(env.dav.coll["displayname"], "Exampleton Events")
        self.assertTrue(env.levels("ok")[-1].startswith("summary calendar=exampleton-events"))
        self.assertTrue(all(m != "DELETE" for m, _p in env.dav.log))

    def test_repeat_run_changes_nothing(self):
        env = Env()
        env.run()
        puts = sum(1 for m, _ in env.dav.log if m == "PUT")
        rc, c = env.run()
        self.assertEqual((rc, c["added"], c["updated"], c["unchanged"]), (0, 0, 0, 3))
        self.assertEqual(sum(1 for m, _ in env.dav.log if m == "PUT"), puts)
        self.assertEqual(len(env.dav.items), 3)
        # the second run asked conditionally (ETag) for pages it had
        cond = [h for u, h in env.web.calls[-5:] if "If-None-Match" in h]
        self.assertTrue(cond)

    def test_reschedule_keeps_identity(self):
        env = Env()
        env.run()
        uid_before = {k for k in env.dav.items}
        env.web.pages[LIBFEED] = json.dumps([
            lib_event(1, "Winter Story Time", "2026-12-20T13:00:00", "2026-12-20T14:00:00")])
        rc, c = env.run()
        self.assertEqual((c["added"], c["updated"]), (0, 1))
        self.assertEqual(set(env.dav.items), uid_before)
        self.assertIn(("20261220T130000", "Winter Story Time"), env.dav.summaries())
        self.assertIn("SEQUENCE:1", env.dav.get("20261220T130000"))

    def test_cancellation_and_postponement(self):
        env = Env()
        env.run()
        pages = env.web.pages
        pages[HF] = ld_page("Exampleton Holiday Festival", "2026-12-12T15:00:00-05:00",
                             "2026-12-13T20:00:00-05:00", "3pm - 8pm", status="EventCancelled")
        pages[SITEMAP] = sitemap([(HF, "2026-12-09")])
        pages[LIBFEED] = json.dumps([
            lib_event(1, "Winter Story Time - POSTPONED", "2026-12-19T14:00:00", "2026-12-19T15:00:00")])
        rc, c = env.run()
        self.assertEqual((c["updated"], c["added"], c["cancelled"]), (3, 0, 2))
        self.assertEqual(len(env.dav.items), 3)
        t = re.sub(r"\r\n[ \t]", "", env.dav.get("20261212T150000"))
        self.assertIn("STATUS:CANCELLED", t)
        self.assertIn("SUMMARY:CANCELLED: Exampleton Holiday Festival", t)
        self.assertIn("STATUS:TENTATIVE", env.dav.get("20261219T140000"))

    def test_missing_time_is_all_day(self):
        pages = base_web()
        pages["TOWN-1-2027"] = cp_page({28: [cp_li(500, "Winter Carnival", "January 23, 2027, All Day")]})
        env = Env(pages)
        env.run()
        t = re.sub(r"\r\n[ \t]", "", env.dav.get("Winter Carnival"))
        self.assertIn("DTSTART;VALUE=DATE:20270123", t)
        self.assertIn("time not announced", t)

    def test_start_without_end(self):
        pages = base_web()
        pages["TOWN-1-2027"] = cp_page({23: [cp_li(501, "Winter Concert", "January 9, 2027, 7:00 PM")]})
        env = Env(pages)
        env.run()
        t = re.sub(r"\r\n[ \t]", "", env.dav.get("Winter Concert"))
        self.assertIn("DTSTART;TZID=America/New_York:20270109T190000", t)
        self.assertIn("DTEND;TZID=America/New_York:20270109T200000", t)
        self.assertIn("end time not announced", t)

    def test_multi_day_hours(self):
        pages = base_web()
        u1, u2 = ME + "summer-fair", ME + "spring-show"
        pages[SITEMAP] = sitemap([(u1, "2026-11-01"), (u2, "2026-11-01")])
        pages[u1] = ld_page("Summer Fair", "2027-06-04T12:00:00-04:00", "2027-06-06T21:00:00-04:00",
                             "Open Friday to Sunday, 12pm - 9pm daily.")
        pages[u2] = ld_page("Spring Show", "2027-05-01T10:00:00-04:00", "2027-05-02T17:00:00-04:00",
                             "Saturday 10am-6pm, Sunday 11am-5pm")
        env = Env(pages)
        env.run()
        s = env.dav.summaries()
        self.assertIn(("20270604T120000", "Summer Fair"), s)
        self.assertIn(("20270605T120000", "Summer Fair"), s)
        self.assertIn(("20270606T120000", "Summer Fair"), s)
        self.assertIn(("20270501", "Spring Show"), s)       # two different daily ranges: not guessed
        self.assertIn(("20270502", "Spring Show"), s)
        self.assertIn("Daily hours not announced", re.sub(r"\r\n[ \t]", "", env.dav.get("20270501")))
        self.assertIn("DTEND;TZID=America/New_York:20270605T210000", env.dav.get("20270605T120000"))

    def test_overnight_stays_one_event(self):
        o = es.split_days("s", "k", "New Year's Eve Party", dt.datetime(2026, 12, 31, 21, tzinfo=TZ),
                          dt.datetime(2027, 1, 1, 1, tzinfo=TZ), TZ)
        self.assertEqual(len(o), 1)

    def test_dst(self):
        pages = base_web()
        pages[LIBFEED] = json.dumps([
            lib_event(7, "Before DST Show", "2027-03-13T15:00:00", "2027-03-13T16:00:00"),
            lib_event(8, "After DST Show", "2027-03-14T15:00:00", "2027-03-14T16:00:00"),
            lib_event(9, "Fall Back Show", "2027-11-07T15:00:00", "2027-11-07T16:00:00")])
        env = Env(pages)
        env.run()
        self.assertIn("DTSTART;TZID=America/New_York:20270314T150000", env.dav.get("After DST"))
        occ = es._library_event({"id": "library", "address": ""}, es.Ctx(None, TZ, TODAY, dt.date(2028, 1, 1),
                                lambda *a: True), json.loads(pages[LIBFEED])[1],
                                {"Family Events"})[0]
        self.assertEqual(occ.start.utcoffset(), dt.timedelta(hours=-4))
        occ2 = es._library_event({"id": "library", "address": ""}, es.Ctx(None, TZ, TODAY, dt.date(2028, 1, 1),
                                 lambda *a: True), json.loads(pages[LIBFEED])[0],
                                 {"Family Events"})[0]
        self.assertEqual(occ2.start.utcoffset(), dt.timedelta(hours=-5))
        t = env.dav.get("After DST")
        self.assertIn("BEGIN:DAYLIGHT\r\nTZOFFSETFROM:-0500\r\nTZOFFSETTO:-0400\r\nTZNAME:EDT\r\n"
                      "DTSTART:20270314T020000\r\nEND:DAYLIGHT", t)
        self.assertIn("TZOFFSETFROM:-0400\r\nTZOFFSETTO:-0500\r\nTZNAME:EST\r\nDTSTART:20271107T020000", t)

    def test_vtimezone_is_built_once(self):
        """Every entry of a calendar carries it, and building it takes most of the time of an entry."""
        self.assertIs(es.vtimezone("Europe/Paris", 2027, 2028), es.vtimezone("Europe/Paris", 2027, 2028))

    def test_vtimezone_other_zones(self):
        v = es.vtimezone("Europe/Berlin", 2027, 2027)
        self.assertIn("TZOFFSETFROM:+0100\nTZOFFSETTO:+0200\nTZNAME:CEST\nDTSTART:20270328T020000", v)
        self.assertIn("TZOFFSETFROM:+0200\nTZOFFSETTO:+0100\nTZNAME:CET\nDTSTART:20271031T030000", v)
        v = es.vtimezone("Australia/Sydney", 2027, 2027)      # southern hemisphere: DST at the year start
        self.assertIn("BEGIN:DAYLIGHT\nTZOFFSETFROM:+1100\nTZOFFSETTO:+1100", v)
        v = es.vtimezone("Asia/Kolkata", 2027, 2028)           # no DST: one observance
        self.assertEqual(v.count("BEGIN:STANDARD"), 1)
        self.assertIn("TZOFFSETTO:+0530", v)
        env = Env(timezone="Europe/Berlin")
        ev = lib_event(7, "Summer Show", "2027-07-03T15:00:00", "2027-07-03T16:00:00")
        ev["timezone"] = "Europe/Berlin"
        env.web.pages[LIBFEED] = json.dumps([ev])
        env.run()
        t = env.dav.get("Summer Show")
        self.assertIn("TZID:Europe/Berlin", t)
        self.assertIn("DTSTART;TZID=Europe/Berlin:20270703T150000", t)

    def test_rain_date_merged(self):
        pages = base_web()
        pages["CHAMBER"] = tribe([
            tribe_event(201, "Main Street Fair", "2027-10-10 11:00:00", "2027-10-10 18:00:00",
                        desc="<p>Rain Date: October 17th</p>"),
            tribe_event(202, "Main Street Fair Rain Date", "2027-10-17 00:00:00", "2027-10-17 23:59:59",
                        all_day=True),
            tribe_event(203, "Chamber Dinner Meeting", "2027-01-12 18:00:00", "2027-01-12 21:00:00")])
        env = Env(pages)
        env.run()
        s = env.dav.summaries()
        self.assertIn(("20271010T110000", "Main Street Fair"), s)
        self.assertFalse([x for x in s if "Rain Date" in x[1]])
        self.assertFalse([x for x in s if "Chamber" in x[1]])
        self.assertIn("Rain date: October 17th", re.sub(r"\r\n[ \t]", "", env.dav.get("Street Fair")))

    def test_source_outage_changes_nothing(self):
        env = Env()
        env.run()
        before = dict(env.dav.items)
        env.web.pages[SITEMAP] = 500
        for i in range(1, 5):
            rc, c = env.run(advance_h=24)
            self.assertEqual(rc, 1)
            self.assertEqual(c["sources_failed"], 1)
            self.assertEqual(env.dav.items, before, "nothing may change while a source is down")
            self.assertEqual(c["held"], 2)               # festival days keep the organizer's data
            if i < 4:
                self.assertFalse(env.levels("warn"), env.lines)
        self.assertTrue([t for t in env.levels("warn") if "source_failed" in t and "failures=4" in t])
        env.web.pages[SITEMAP] = sitemap([(HF, "2026-01-31")])
        rc, c = env.run(advance_h=24)
        self.assertEqual((rc, c["updated"], c["added"]), (0, 0, 0))
        self.assertTrue([t for t in env.levels("ok") if t.startswith("recovered") and "festivals" in t])

    def test_backoff_skips_requests(self):
        env = Env()
        env.web.pages[SITEMAP] = 500
        env.run()
        env.run()
        env.run()                                       # 3 failures: next try 4 h later
        n = len(env.web.calls)
        rc, c = env.run(advance_h=1)
        self.assertEqual(c["sources_skipped"], 1)
        self.assertFalse([u for u, _ in env.web.calls[n:] if "event-pages-sitemap" in u])

    def test_empty_and_invalid_feeds(self):
        env = Env()
        env.run()
        before = dict(env.dav.items)
        env.web.pages[LIBFEED] = "[]"
        env.web.pages[SITEMAP] = "<html>oops</html>"
        env.web.pages["TOWN-12-2026"] = "<html>maintenance</html>"
        rc, c = env.run()
        self.assertEqual(c["sources_failed"], 3)
        self.assertEqual(c["sources_ok"], 1)            # chamber: empty is allowed there
        self.assertEqual(env.dav.items, before)
        errs = {s: v.get("last_error", "") for s, v in env.state.cal("exampleton-events")["sources"].items()}
        self.assertIn("empty", errs["library"])
        self.assertIn("no pages", errs["festivals"])
        self.assertIn("layout", errs["town"])

    def test_event_gone_from_source_is_not_deleted(self):
        env = Env()
        env.run()
        env.web.pages[LIBFEED] = json.dumps([
            lib_event(3, "Balloon Animal Show", "2026-12-30T14:00:00", "2026-12-30T15:00:00")])
        rc, c = env.run()
        self.assertEqual((c["missing"], c["added"]), (1, 1))
        self.assertIn(("20261219T140000", "Winter Story Time"), env.dav.summaries())

    def test_too_many_changes_blocks_all_writes(self):
        env = Env(max_initial_import=2)
        rc, c = env.run()
        self.assertEqual(rc, 1)
        self.assertEqual(env.dav.items, {})
        self.assertTrue([t for t in env.levels("warn") if t.startswith("too_many_changes")])
        rc, c = env.run(force=True)
        self.assertEqual((rc, len(env.dav.items)), (0, 3))

    def test_dry_run_writes_nothing(self):
        env = Env()
        rc, c = env.run(dry_run=True)
        self.assertEqual((rc, c["added"], env.dav.items), (0, 3, {}))
        self.assertIn("WOULD ADD 2026-12-12 15:00-20:00 Exampleton Holiday Festival", env.out)
        self.assertEqual(env.syslog.records, [])        # no syslog lines in a dry run
        self.assertEqual(env.state.cal("exampleton-events")["sources"]["library"].get("failures"), 0)

    def test_past_entries_frozen_and_unmanaged_untouched(self):
        env = Env()
        env.run()
        foreign = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:phone-made-1\r\nDTSTART;VALUE=DATE:20261220"
                   "\r\nSUMMARY:Added by hand\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        env.dav.items[COLL + "phone-made-1.ics"] = ('"f1"', foreign)
        env.today = dt.date(2026, 12, 14)               # the festival is now in the past
        env.web.pages[HF] = ld_page("Exampleton Holiday Festival (renamed)", "2026-12-12T15:00:00-05:00",
                                     "2026-12-13T20:00:00-05:00", "3pm - 8pm")
        rc, c = env.run()
        self.assertEqual(c["updated"], 0)
        self.assertEqual(env.dav.items[COLL + "phone-made-1.ics"], ('"f1"', foreign))
        self.assertTrue([t for t in env.levels("info") if t.startswith("unmanaged_items")])
        self.assertIn(("20261212T150000", "Exampleton Holiday Festival"), env.dav.summaries())

    def test_conflict_is_skipped(self):
        env = Env()
        env.run()
        href = next(h for h, (e, t) in env.dav.items.items() if "Story Time" in t)
        e, t = env.dav.items[href]
        env.dav.items[href] = ('"changed-by-someone"', t)
        real = es.CalDAV.list_items
        es.CalDAV.list_items = lambda self, p: {h: ((e if h == href else v[0]), v[1]) for h, v in real(self, p).items()}
        try:
            env.web.pages[LIBFEED] = json.dumps([
                lib_event(1, "Winter Story Time", "2026-12-19T15:00:00", "2026-12-19T16:00:00")])
            rc, c = env.run()
        finally:
            es.CalDAV.list_items = real
        self.assertEqual((c["conflicts"], c["updated"]), (1, 0))


class TestCalDAVFailures(unittest.TestCase):
    def test_radicale_down(self):
        env = Env()
        env.dav.down = True
        rc, c = env.run()
        self.assertEqual(rc, 2)
        self.assertTrue([t for t in env.levels("info") if "caldav_unreachable" in t and "failures=1" in t])
        rc, c = env.run()
        self.assertTrue([t for t in env.levels("warn") if "caldav_unreachable" in t and "failures=2" in t])
        env.dav.down = False
        rc, c = env.run()
        self.assertEqual(rc, 0)
        self.assertTrue([t for t in env.levels("ok") if t.startswith("recovered") and "caldav" in t])

    def test_auth_failure_is_crit_and_secret_never_logged(self):
        env = Env()
        env.dav.password = "something-else"
        rc, c = env.run()
        self.assertEqual(rc, 2)
        self.assertTrue([t for t in env.levels("crit") if t.startswith("caldav_auth")])
        self.assertNotIn(PASSWORD, json.dumps(env.lines) + env.out)

    def test_collection_missing(self):
        env = Env(provisioned=False)
        rc, c = env.run()
        self.assertEqual(rc, 2)
        self.assertTrue([t for t in env.levels("crit") if t.startswith("collection_missing")])
        self.assertEqual(env.dav.items, {})

    def test_provision_idempotent(self):
        env = Env(provisioned=False)
        log = lambda *a: None
        self.assertEqual(es.provision(env.cal, env.client, log, False), "created")
        self.assertEqual(es.provision(env.cal, env.client, log, False), "unchanged")
        env.cal["color"] = "#00FF00FF"
        self.assertEqual(es.provision(env.cal, env.client, log, False), "updated")
        self.assertTrue(all(m != "DELETE" for m, _ in env.dav.log))


class TestFetcher(unittest.TestCase):
    def mk(self, pages):
        tmp = tempfile.mkdtemp(dir=BASE.name)
        self.slept = []
        self.clock = Clock()
        web = Web(pages)
        f = es.Fetcher(tmp, "towncal/test", transport=web, sleep=self.slept.append, clock=self.clock)
        return f, web

    def test_robots_disallow_and_crawl_delay(self):
        f, web = self.mk({"https://www.example.org/a": "x", "https://www.example.org/b": "y"})
        with self.assertRaises(es.FetchError):
            f.get("https://www.example.org/RSS.aspx")
        f.get("https://www.example.org/a")
        f.get("https://www.example.org/b")
        self.assertTrue(self.slept and max(self.slept) >= 9.9)   # Crawl-delay 10 honoured

    def test_retry_after_blocks_host(self):
        f, web = self.mk({"https://x.test/p": 429})
        with self.assertRaises(es.FetchError):
            f.get("https://x.test/p")
        n = len(web.calls)
        with self.assertRaises(es.FetchError) as cm:
            f.get("https://x.test/p")
        self.assertIn("Retry-After", str(cm.exception))
        self.assertEqual(len(web.calls), n)                     # no request while blocked

    def test_cache_and_offline(self):
        f, web = self.mk({"https://x.test/p": "hello"})
        self.assertEqual(f.get("https://x.test/p", max_age=3600), "hello")
        n = len(web.calls)
        self.assertEqual(f.get("https://x.test/p", max_age=3600), "hello")
        self.assertEqual(len(web.calls), n)
        f.offline = True
        self.assertEqual(f.get("https://x.test/p"), "hello")
        with self.assertRaises(es.FetchError):
            f.get("https://x.test/other")

    def test_network_error_retries_then_fails(self):
        f, web = self.mk({"https://x.test/p": es.FetchError("network: timed out")})
        with self.assertRaises(es.FetchError):
            f.get("https://x.test/p")
        self.assertEqual(len([u for u, _ in web.calls if u.endswith("/p")]), 3)


class TestHtmlToTextTime(unittest.TestCase):
    def test_openers_without_an_end_do_not_stall_the_run(self):
        """120 kB of '<' or '<script ' took over 10 s (quadratic); it must take a moment."""
        for unit in ("<", "<script ", "<style><script ", "<li ", "< br "):
            with self.subTest(unit=unit):
                text = "Before " + unit * (120000 // len(unit))
                t0 = time.process_time()
                self.assertTrue(es.html_to_text(text).startswith("Before"))
                self.assertLess(time.process_time() - t0, 3)

    def test_text_after_the_last_tag_is_kept(self):
        self.assertEqual(es.html_to_text("<p>Doors <b>open</b></p>under 5 < 10 dollars"),
                         "Doors open\nunder 5 < 10 dollars")
        self.assertEqual(es.html_to_text("a<script>x</script>b<STYLE>y</STYLE>c<script>d"), "a b cd")


class TestMain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=BASE.name)
        self.pw = os.path.join(self.tmp, "caldav.pass")
        with open(self.pw, "w") as f:
            f.write(PASSWORD + "\n")
        os.chmod(self.pw, 0o600)
        self.conf = os.path.join(self.tmp, "towncal.toml")
        with open(os.path.join(ROOT, "towncal.example.toml")) as f:
            src = f.read()
        self.example = src
        for old, new in (('"~/.config/towncal/caldav.pass"', '"%s"' % self.pw),
                         ('"~/.local/state/towncal"', '"%s"' % self.tmp)):
            self.assertIn(old, src)
            src = src.replace(old, new)
        with open(self.conf, "w") as f:
            f.write(src)

    def main(self, argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        kw.setdefault("environ", {})
        kw.setdefault("log_handlers", [])
        with redirect_stdout(out), redirect_stderr(err):
            rc = es.main(["--config", self.conf] + argv, **kw)
        return rc, out.getvalue(), err.getvalue()

    def test_shipped_config_loads(self):
        cfg = es.load_config(self.conf)
        self.assertEqual(cfg["calendar"][0]["collection"], COLL)
        self.assertEqual(cfg["calendar"][0]["display_name"], "Exampleton Events")
        self.assertEqual(cfg["global"]["user_agent"], es.DEFAULT_USER_AGENT)
        self.assertTrue(es.DEFAULT_USER_AGENT.startswith("towncal/" + es.VERSION))

    def test_shipped_filters(self):
        # bare holidays and office notices out, events in
        cal = es.load_config(self.conf)["calendar"][0]
        f = es.Filters(cal.get("filters"))
        for t in ("Christmas Eve", "Christmas Day", "New Year's Eve", "New Year\u2019s Day",
                  "Thanksgiving", "Memorial Day", "Labor Day Observed", "Village Board Meeting",
                  "Zoning Board of Appeals", "Town Offices Closed", "Garbage Pickup Schedule"):
            self.assertFalse(f.keep(t), t)
        for t in ("Exampleton Holiday Festival", "Memorial Day Parade", "Christmas Tree Lighting",
                  "New Year's Eve Fireworks", "Halloween Parade", "Concert in the Park", "Gingerbread Houses"):
            self.assertTrue(f.keep(t), t)

    def test_lock_prevents_overlap(self):
        with es.run_lock(os.path.join(self.tmp, es.LOCK_NAME)):
            rc, out, err = self.main(["run"], transport=Web({}), dav_transport=Dav())
        self.assertEqual(rc, 0)
        self.assertIn("busy", err)
        with es.run_lock(os.path.join(self.tmp, es.LOCK_NAME)):   # released again
            pass

    def test_provision_and_offline_run_through_main(self):
        dav = Dav()
        cap = Capture()
        rc, out, err = self.main(["provision"], dav_transport=dav, log_handlers=[cap])
        self.assertEqual(rc, 0)
        self.assertIn("provision exampleton-events: created", out)
        rc, out2, err2 = self.main(["run", "--offline"], transport=Web({}), dav_transport=dav, log_handlers=[cap])
        self.assertEqual(rc, 1)                             # nothing cached: every source fails
        self.assertEqual(dav.items, {})
        rc, out3, err3 = self.main(["status"])
        self.assertIn("calendar exampleton-events", out3)
        self.assertTrue([m for m in cap.records if m.startswith("level=warn summary calendar=exampleton-events")])
        self.assertFalse([m for m in cap.records if m.startswith("level=ok")])
        self.assertNotIn(PASSWORD, out + err + out2 + err2 + out3 + err3 + json.dumps(cap.records))

    def test_offline_dry_run_without_cache(self):
        dav = Dav()
        dav.coll = {"displayname": "Exampleton Events", "description": "", "color": "#2E7D32FF"}
        rc, out, err = self.main(["run", "--dry-run", "--offline"], transport=Web({}), dav_transport=dav)
        self.assertEqual(rc, 1)
        self.assertIn("dry run: nothing written", out)
        self.assertIn("offline and not cached", err)
        self.assertEqual(dav.items, {})
        self.assertFalse([m for m, _p in dav.log if m == "PUT"])

    def test_password_file_must_be_private(self):
        os.chmod(self.pw, 0o640)
        rc, out, err = self.main(["run"], transport=Web({}), dav_transport=Dav())
        self.assertEqual(rc, 2)
        self.assertIn("password_unavailable", err)
        self.assertIn("chmod 600", err)
        self.assertNotIn(PASSWORD, out + err)

    def test_password_from_environment(self):
        with open(self.conf, "w") as f:
            f.write(self.example.replace('password_file = "~/.config/towncal/caldav.pass"', "")
                    .replace('"~/.local/state/towncal"', '"%s"' % self.tmp))
        rc, out, err = self.main(["provision"], dav_transport=Dav())
        self.assertEqual(rc, 2)
        self.assertIn("TOWNCAL_PASSWORD", err)
        dav = Dav()
        rc, out, err = self.main(["provision"], dav_transport=dav, environ={"TOWNCAL_PASSWORD": PASSWORD})
        self.assertEqual(rc, 0, err)
        self.assertIsNotNone(dav.coll)
        self.assertNotIn(PASSWORD, out + err)

    def test_user_agent_is_sent(self):
        web = Web(base_web())
        dav = Dav()
        dav.coll = {"displayname": "Exampleton Events", "description": "", "color": "#2E7D32FF"}
        with unittest.mock.patch.object(es.Fetcher, "_wait", lambda self, host, delay: None):
            self.main(["run", "--dry-run"], transport=web, dav_transport=dav)
        uas = {h.get("User-Agent") for _u, h in web.calls}
        self.assertEqual(uas, {es.DEFAULT_USER_AGENT})

    def test_runs_as_a_plain_script(self):
        # up to 0.3.0 a function was defined after the cli() call: it was missing when the file itself
        # was run ("python3 towncal.py ..."), and every command crashed
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.tmp}
        r = subprocess.run([sys.executable, os.path.join(ROOT, "towncal.py"), "--config", self.conf, "status"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("calendar exampleton-events", r.stdout)

    def test_help_and_version(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            es.main(["--version"])
        self.assertEqual(out.getvalue().strip(), "towncal " + es.VERSION)
        self.assertEqual(es.default_config_path({"XDG_CONFIG_HOME": "/x"}), "/x/towncal/towncal.toml")
        self.assertEqual(es.default_config_path({"TOWNCAL_CONFIG": "/y.toml"}), "/y.toml")



class TestOtherServers(unittest.TestCase):
    """Answers that differ from Radicale's: how a server names an item, and how it says that there is no calendar."""

    def items(self, base, coll, prefix):
        def transport(method, url, headers, body, timeout):
            self.assertEqual(url, base + coll)
            return 207, {}, ("<m:multistatus xmlns:m='DAV:' xmlns:c='urn:ietf:params:xml:ns:caldav'>" + "".join(
                "<m:response><m:href>%s%s</m:href><m:propstat><m:prop><m:getetag>1</m:getetag><c:calendar-data>%s</c:calendar-data>"
                "</m:prop></m:propstat></m:response>" % (prefix, x, t) for x, t in ((coll, ""), (coll + "a%40b.ics", "x"))) +
                "</m:multistatus>").encode()
        return list(es.CalDAV(base, "u", "p", transport=transport).list_items(coll))

    def test_the_address_of_an_item(self):
        host, nc, coll = "https://cloud.example.org", "/remote.php/dav", "/calendars/alice/town/"
        for base, path, prefix in ((host, coll, ""), (host, nc + coll, ""), (host + nc, coll, nc), (host + nc + "/", coll, nc),
                                   (host, coll, host), (host + nc, coll, host + nc), (host + nc, coll, "http://inner:80" + nc),
                                   (host + "/dav", coll, ""),                    # a proxy that takes the part away
                                   (host + "/dav", "/dav/town/", ""), (host + "/dav", "/dav/town/", "/dav")):
            self.assertEqual(self.items(base.rstrip("/"), path, prefix), [path + "a@b.ics"], (base, path, prefix))

    def test_a_server_that_wants_digest(self):
        for asks, digest in (('Digest realm="x", qop="auth"', True), ('Basic realm="x"', False), ('Digest realm="x", Basic realm="x"', False), ("", False)):
            client = es.CalDAV("http://127.0.0.1", "u", "p", transport=lambda *a: (401, {"www-authenticate": asks}, b""))
            with self.assertRaises(es.DavAuthError) as e:
                client.props("/a/b/")
            self.assertEqual(("Digest login" in str(e.exception), "check caldav_user" in str(e.exception)), (digest, not digest))

    def test_no_calendar_inside_of_a_207(self):
        for status, want in (("404 Not Found", None), ("404", None), ("200 OK", {})):
            xml = "<d:multistatus xmlns:d='DAV:'><d:response><d:href>/a/b/</d:href><d:status>HTTP/1.1 %s</d:status></d:response></d:multistatus>"
            client = es.CalDAV("http://127.0.0.1", "u", "p", transport=lambda *a: (207, {}, (xml % status).encode()))
            self.assertEqual(client.props("/a/b/"), want)
        # a property that is missing is no missing calendar
        env = Env()
        self.assertTrue(env.client.props(COLL)["calendar"])


if __name__ == "__main__":
    try:
        unittest.main(verbosity=1)
    finally:
        BASE.cleanup()
