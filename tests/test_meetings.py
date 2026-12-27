# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the meeting source types (Legistar, CivicClerk, eSCRIBE, IQM2), the helper that every
newer source type shares (event_occs) and the only_* filters. No network: a fake transport serves
answers in the shapes of the real platforms, filled with made-up towns, places and meetings.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import html
import json
import os
import re
import tempfile
import unittest
import urllib.parse

from test_towncal import BASE, TODAY, TZ, Env, es


def fetch(src, pages, days=120, robots=None, today=TODAY, filters=None):
    """Run one adapter over fake pages: [(substring of the URL, body | status)], first match wins.
    Returns (occs, ctx, calls); a call is (url, headers, posted data or None)."""
    calls = []

    def transport(url, headers, timeout, data=None):
        """Serve robots.txt and the pages."""
        if url.endswith("/robots.txt"):
            return (200, {}, robots.encode()) if robots else (404, {}, b"")
        calls.append((url, dict(headers), data))
        for part, body in pages:
            if part in urllib.parse.unquote(url):
                if isinstance(body, int):
                    return body, {}, b""
                return 200, {}, (body if isinstance(body, str) else json.dumps(body)).encode()
        return 404, {}, b""

    src = {"id": "src", "name": "Source", **src}
    fetcher = es.Fetcher(tempfile.mkdtemp(dir=BASE.name), "towncal/test", transport=transport, sleep=lambda s: None)
    logs = []
    ctx = es.Ctx(fetcher, TZ, today, today + dt.timedelta(days=days), es.Filters(filters, src).keep,
                 log=lambda level, text: logs.append((level, text)))
    out = es.ADAPTERS[src["type"]](src, ctx)
    ctx.logs = logs
    return out, ctx, calls


def load_source(src, **cal):
    """load_config of a config with this one source (ValueError when it is refused)."""
    def val(v):
        """A TOML value; JSON writes the same for these simple values."""
        if isinstance(v, dict):
            return "{" + ", ".join("%s = %s" % (json.dumps(k), val(x)) for k, x in v.items()) + "}"
        return json.dumps(v)

    lines = ['[global]', 'caldav_url = "http://127.0.0.1:5232"', 'caldav_user = "u"', '[[calendar]]',
             'name = "c"', 'collection = "/u/c/"', 'display_name = "C"', 'timezone = "America/New_York"']
    lines += ["%s = %s" % (k, val(v)) for k, v in cal.items()]
    lines += ["[[calendar.source]]"] + ["%s = %s" % (k, val(v)) for k, v in {"id": "s", **src}.items()]
    path = os.path.join(tempfile.mkdtemp(dir=BASE.name), "c.toml")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return es.load_config(path)


class TestEventOccs(unittest.TestCase):
    def setUp(self):
        self.ctx = es.Ctx(None, TZ, TODAY, TODAY + dt.timedelta(days=60), lambda t, c="": True)
        self.src = {"id": "s", "type": "x"}

    def occs(self, start, end=None, src=None, **kw):
        return es.event_occs(src or self.src, self.ctx, 7, kw.pop("title", "Winter Fair"), start, end, **kw)

    def test_timed_without_zone_is_the_calendars_zone(self):
        o, = self.occs(dt.datetime(2026, 12, 10, 19), dt.datetime(2026, 12, 10, 21))
        self.assertEqual((o.key, o.start.isoformat(), o.end.hour), ("s:7", "2026-12-10T19:00:00-05:00", 21))

    def test_timed_with_zone_is_kept_as_that_moment(self):
        o, = self.occs(dt.datetime(2026, 12, 11, 1, tzinfo=dt.timezone.utc))
        self.assertEqual((o.day, o.start.hour, o.end), (dt.date(2026, 12, 10), 20, None))

    def test_all_day_end_day_included(self):
        out = self.occs(dt.date(2026, 12, 10), dt.date(2026, 12, 12), notes=["n"])
        self.assertEqual([(o.key, o.day.day) for o in out], [("s:7#0", 10), ("s:7#1", 11), ("s:7#2", 12)])
        self.assertIsNone(out[0].start)
        self.assertEqual(out[0].notes, ["n", "Daily hours not announced."])
        self.assertIsNot(out[0].notes, out[1].notes)

    def test_window(self):
        self.assertEqual(self.occs(dt.date(2026, 12, 7)), [])
        self.assertEqual(self.occs(TODAY + dt.timedelta(days=61)), [])
        self.assertEqual(len(self.occs(TODAY + dt.timedelta(days=60))), 1)
        self.assertEqual(len(self.occs(dt.date(2026, 12, 6), dt.date(2026, 12, 8))), 3)     # still on

    def test_long_event_is_left_out_not_an_error(self):
        self.assertEqual(self.occs(dt.date(2026, 12, 1), dt.date(2027, 1, 1)), [])
        self.assertEqual((self.ctx.too_long, self.ctx.parse_errors), (1, 0))
        self.assertEqual(len(self.occs(dt.date(2026, 12, 1), dt.date(2026, 12, 31))), 31)

    def test_no_title_is_an_error(self):
        with self.assertRaises(ValueError):
            self.occs(dt.date(2026, 12, 10), title=" ")

    def test_unsafe_links_and_long_text(self):
        o, = self.occs(dt.date(2026, 12, 10), source_url="javascript:alert(1)", website="https://a.example.org/x",
                       description="x" * 9000, venue=" Town\n Hall ")
        self.assertEqual((o.source_url, o.website, len(o.description), o.venue),
                         ("https://a.example.org/x", "https://a.example.org/x", 4000, "Town Hall"))
        o, = self.occs(dt.date(2026, 12, 10), src=dict(self.src, use_description=False), description="x")
        self.assertEqual(o.description, "")

    def test_odd_ids_become_a_safe_key(self):
        o, = es.event_occs(self.src, self.ctx, "a b#c", "Fair", dt.date(2026, 12, 10))
        self.assertRegex(o.key, r"^s:h[0-9a-f]{32}$")

    def test_status(self):
        self.assertEqual(es.status_of("Fair", "Cancelled"), "CANCELLED")
        self.assertEqual(es.status_of("Fair - POSTPONED", None, "Cancelled"), "POSTPONED")
        self.assertEqual(es.status_of("Fair", "The talk of last week was cancelled. " * 4), "CONFIRMED")

    def test_clock_time(self):
        for text, want in (("2:00 PM", dt.time(14)), ("9 a.m.", dt.time(9)), ("12:30 am", dt.time(0, 30)),
                           ("TBD", None), (None, None), ("13:00 PM", None)):
            self.assertEqual(es.clock_time(text), want, text)


def legistar(id_, body, date, time="7:00 PM", **over):
    ev = {"EventId": id_, "EventGuid": "0", "EventBodyId": 1, "EventBodyName": body,
          "EventDate": date + "T00:00:00", "EventTime": time, "EventAgendaStatusName": "Final",
          "EventLocation": "Council Chamber, Town Hall\r\n1 Main Street\r\nExampleton, ST  00000",
          "EventComment": None, "EventItems": [],
          "EventInSiteURL": "https://exampleton.legistar.com/MeetingDetail.aspx?LEGID=%d&GID=1&G=0" % id_}
    ev.update(over)
    return ev


class TestLegistar(unittest.TestCase):
    SRC = {"type": "legistar", "client": "exampleton"}

    def test_meetings(self):
        out, ctx, calls = fetch(self.SRC, [("/exampleton/events", [
            legistar(1, "*Town Council", "2026-12-15", EventComment="Special Meeting"),
            legistar(2, "Parks Committee", "2026-12-16", EventAgendaStatusName="Cancelled"),
            legistar(3, "Library Board", "2026-12-17", time=None),
            legistar(4, "Zoning Board", "2026-12-18", EventLocation=None, EventComment="Cancellation Notice"),
            legistar(5, None, "2026-12-18"), legistar(6, "Old Board", "2026-11-18")])])
        self.assertEqual([(o.key, o.title, o.status) for o in out], [
            ("src:1", "Town Council", "CONFIRMED"), ("src:2", "Parks Committee", "CANCELLED"),
            ("src:3", "Library Board", "CONFIRMED"), ("src:4", "Zoning Board", "CANCELLED")])
        o = out[0]
        self.assertEqual((o.start.isoformat(), o.end), ("2026-12-15T19:00:00-05:00", None))
        self.assertEqual((o.venue, o.address), ("Council Chamber, Town Hall", "1 Main Street, Exampleton, ST 00000"))
        self.assertEqual((o.description, o.category), ("Special Meeting", "Public meeting"))
        self.assertIn("LEGID=1", o.source_url)
        self.assertIsNone(out[2].start)
        self.assertEqual((ctx.items_seen, ctx.parse_errors), (6, 1))
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0][0]).query)
        self.assertEqual(q["$filter"], ["EventDate ge datetime'2026-12-08' and EventDate le datetime'2027-04-07'"])

    def test_pages(self):
        full = [legistar(i, "Board %d" % i, "2026-12-15") for i in range(500)]
        out, _ctx, calls = fetch(self.SRC, [("$skip=0", full), ("$skip=500", [legistar(900, "Last", "2026-12-15")])])
        self.assertEqual((len(out), len(calls)), (501, 2))
        out, ctx, calls = fetch(dict(self.SRC, max_pages=1), [("$skip=0", full)])
        self.assertEqual((len(calls), ctx.logs[-1][0]), (1, "warn"))

    def test_other_answers(self):
        for body in ({"Message": "Token is required"}, "<html>"):
            with self.assertRaises(es.SourceError):
                fetch(self.SRC, [("events", body)])


def clerk(id_, name, start, **over):
    ev = {"id": id_, "eventName": name, "eventDescription": "", "startDateTime": start, "isPublished": "Published",
          "categoryName": "Town Council", "meetingEndTime": "1900-01-01T00:00:00Z", "createdByUserId": "0",
          "eventLocation": {"id": 1, "address1": "1 Main Street", "address2": None, "city": "Exampleton",
                            "state": "ST", "zipCode": "00000"}}
    ev.update(over)
    return ev


class TestCivicClerk(unittest.TestCase):
    SRC = {"type": "civicclerk", "client": "exampletonst"}
    API = "https://exampletonst.api.civicclerk.com/v1/Events"

    def test_meetings_and_next_page(self):
        first = {"value": [clerk(1, "Town Council Meeting", "2026-12-15T18:30:00Z",
                                 meetingEndTime="2026-12-15T20:00:00Z"),
                           clerk(2, "Arts Commission - CANCELLED", "2026-12-16T18:30:00Z"),
                           clerk(3, "Draft", "2026-12-16T18:30:00Z", isPublished="Unpublished"),
                           clerk(4, "No Place", "2026-12-17T18:30:00Z", eventLocation=None)],
                 "@odata.nextLink": self.API + "?$skiptoken=x"}
        out, ctx, calls = fetch(self.SRC, [("skiptoken", {"value": [clerk(5, "Later", "2026-12-20T09:00:00Z")]}),
                                           ("/v1/Events", first)])
        self.assertEqual([(o.key, o.status) for o in out], [
            ("src:1", "CONFIRMED"), ("src:2", "CANCELLED"), ("src:4", "CONFIRMED"), ("src:5", "CONFIRMED")])
        # half past six on the town's clock, although the API writes a Z behind it
        self.assertEqual((out[0].start.isoformat(), out[0].end.hour), ("2026-12-15T18:30:00-05:00", 20))
        self.assertIsNone(out[1].end)
        self.assertEqual(out[0].address, "1 Main Street, Exampleton, ST 00000")
        self.assertEqual(out[0].source_url, "https://exampletonst.portal.civicclerk.com/")
        self.assertEqual((ctx.items_seen, len(calls)), (5, 2))

    def test_next_page_stays_on_the_host(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("Events", {"value": [], "@odata.nextLink": "https://other.example.org/x"})])

    def test_category_filter(self):
        page = {"value": [clerk(1, "Regular Meeting", "2026-12-15T18:30:00Z"),
                          clerk(2, "Regular Meeting", "2026-12-16T18:30:00Z", categoryName="Arts Commission")]}
        out, _ctx, _calls = fetch(dict(self.SRC, only_category=["(?i)council"]), [("Events", page)])
        self.assertEqual([(o.key, o.category) for o in out], [("src:1", "Public meeting")])


def escribe(id_, name, start, end, **over):
    ev = {"ID": id_, "MeetingName": name, "StartDate": start, "EndDate": end,
          "Description": "Council Chamber<br/>Town Hall<br/>1 Main Street", "Location": "Council Chamber",
          "TimeOverride": "", "LanguageName": "English"}
    ev.update(over)
    return ev


class TestEscribe(unittest.TestCase):
    SRC = {"type": "escribe", "client": "exampleton"}
    ID = "3a62b012-0000-4000-8000-0000000000%02d"

    def test_meetings(self):
        out, _ctx, calls = fetch(self.SRC, [("GetCalendarMeetings", {"d": [
            escribe(self.ID % 1, "Budget Committee", "2027/01/18 09:30:00", "2027/01/18 16:30:00"),
            escribe(self.ID % 2, "Board of Health", "2027/01/19 09:30:00", "2027/01/19 10:30:00",
                    Location="CANCELLED", Description="CANCELLED<br/>"),
            escribe(self.ID % 3, "Closed Session", "2027/01/20 09:30:00", "2027/01/20 10:30:00",
                    TimeOverride="Right after the council meeting ")]})])
        self.assertEqual([(o.key, o.status) for o in out], [("src:" + self.ID % 1, "CONFIRMED"),
                                                           ("src:" + self.ID % 2, "CANCELLED"),
                                                           ("src:" + self.ID % 3, "CONFIRMED")])
        o = out[0]
        self.assertEqual((o.start.isoformat(), o.end.hour), ("2027-01-18T09:30:00-05:00", 16))
        self.assertEqual((o.venue, o.address), ("Council Chamber", "Town Hall, 1 Main Street"))
        self.assertEqual(o.source_url, "https://pub-exampleton.escribemeetings.com/Meeting.aspx?Id=%s&lang=English"
                         % (self.ID % 1))
        self.assertEqual((out[1].venue, out[1].address), ("", ""))
        self.assertEqual(out[2].notes, ["Time as published: Right after the council meeting."])
        self.assertEqual(json.loads(calls[0][2]), {"calendarStartDate": "2026-12-08T00:00:00-05:00",
                                                   "calendarEndDate": "2027-04-08T00:00:00-04:00"})
        self.assertEqual(len(calls), 1)

    def test_cancelled_by_a_document_and_no_end(self):
        paper = lambda *titles: [{"Title": t, "Format": ".pdf"} for t in titles]
        out = fetch(self.SRC, [("GetCalendarMeetings", {"d": [
            escribe(self.ID % n, "Audit Committee", "2027/01/%d 13:00:00" % (10 + n), "2027/01/%d %s" % (10 + n, end),
                    MeetingDocumentLink=papers)
            for n, (end, papers) in enumerate((
                ("23:55:00", paper("Agenda", "Notice of Meeting Cancellation")), ("22:30:00", paper("Meeting Notice")),
                ("15:00:00", paper("Report on the cancelled bridge")), ("15:00:00", None)))]})])[0]
        self.assertEqual([(o.status, o.end and o.end.strftime("%H:%M")) for o in out],
                         [("CANCELLED", None), ("CONFIRMED", "22:30"), ("CONFIRMED", "15:00"), ("CONFIRMED", "15:00")])

    def test_only_a_document_about_the_meeting_itself_counts(self):
        for title, want in (
                ("Notice of Meeting Cancellation", "CANCELLED"), ("Meeting Cancelled", "CANCELLED"), ("MEETING CANCELED.", "CANCELLED"),
                ("Notice of Cancellation of the Meeting", "CANCELLED"), ("Meeting Cancellation Notice", "CANCELLED"),
                ("Public Notice of Postponement of Meeting", "POSTPONED"), ("Postponed Meeting", "POSTPONED"),
                ("Public Notice - Cancellation of the Tax Sale", "CONFIRMED"), ("Minutes of the Meeting - Postponed Items", "CONFIRMED"),
                ("Notice: by-law for cancelled permits", "CONFIRMED"), ("Meeting Notice", "CONFIRMED"), ("Agenda", "CONFIRMED"),
                ("Report on the cancelled bridge", "CONFIRMED"), ("Notice of Meeting Cancellation Fees", "CONFIRMED"),
                ("Cancelled Meeting Room Bookings", "CONFIRMED"), ("", "CONFIRMED")):
            out = fetch(self.SRC, [("GetCalendarMeetings", {"d": [escribe(
                self.ID % 1, "Council", "2027/01/18 09:30:00", "2027/01/18 16:30:00",
                MeetingDocumentLink=[{"Title": "Agenda"}, {"Title": title}])]})])[0]
            with self.subTest(title):
                self.assertEqual([o.status for o in out], [want])

    def test_only_the_filled_in_end_is_no_end(self):
        for end, want in (("2027/01/18 23:55:00", [None]), ("2027/01/18 23:59:00", ["23:59"]), ("2027/01/18 23:54:00", ["23:54"]),
                          ("2027/01/20 23:55:00", [None] * 3), (None, [None])):
            out = fetch(self.SRC, [("GetCalendarMeetings", {"d": [escribe(self.ID % 1, "Budget Days", "2027/01/18 09:30:00", end)]})])[0]
            self.assertEqual([o.end and o.end.strftime("%H:%M") for o in out], want, end)

    def test_the_meeting_s_own_words_come_first(self):
        out = fetch(self.SRC, [("GetCalendarMeetings", {"d": [escribe(
            self.ID % 1, "Council", "2027/01/18 09:30:00", "2027/01/18 16:30:00", Location="POSTPONED",
            MeetingDocumentLink=[{"Title": "Meeting Cancelled"}])]})])[0]
        self.assertEqual([o.status for o in out], ["POSTPONED"])

    def test_error_answer(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("GetCalendarMeetings", {"Message": "There was an error"})])


def iqm2_row(id_, tip):
    t = html.escape(tip).replace("\r", "&#13;").replace("\t", "&#09;")
    return ('<div class="RowIcon"><a href="javascript:void(0);"><img class=\'MeetingIcon\' title="%s" /></a></div>'
            '<div class="RowLink"><a href="/Citizens/Detail_Meeting.aspx?ID=%d" title="%s" >Dec 14</a></div>'
            '<a href="/Citizens/Detail_Meeting.aspx?ID=%d">Agenda</a>' % (t, id_, t, id_))


def iqm2_tip(when, board, kind="Regular Meeting", status="Scheduled",
             place=("Council Chamber", "Town Hall, 1 Main Street, Exampleton, ST  00000")):
    return "%s\r\rBoard:\t%s\rType:\t%s\rStatus:\t%s\r\r%s" % (when, board, kind, status,
                                                              "\r".join("\t" + p for p in place))


class TestIqm2(unittest.TestCase):
    SRC = {"type": "iqm2", "client": "exampletonst"}

    def page(self, *rows):
        return '<html><div id="ContentPlaceholder1_pnlMeetings" class="Section">%s</div></html>' % "".join(rows)

    def test_meetings(self):
        out, ctx, calls = fetch(self.SRC, [("View=List", self.page(
            iqm2_row(41, iqm2_tip("MONDAY, DECEMBER 14, 2026  11:00 AM", "Parks & Trees Committee")),
            iqm2_row(42, iqm2_tip("TUESDAY, JANUARY 5, 2027  7:00 PM", "Town Council", status="Cancelled")),
            iqm2_row(43, iqm2_tip("NO DATE", "Town Council"))))])
        self.assertEqual([(o.key, o.title, o.status) for o in out], [
            ("src:41", "Parks & Trees Committee", "CONFIRMED"), ("src:42", "Town Council", "CANCELLED")])
        o = out[0]
        self.assertEqual((o.start.isoformat(), o.venue), ("2026-12-14T11:00:00-05:00", "Council Chamber"))
        self.assertEqual(o.address, "Town Hall, 1 Main Street, Exampleton, ST 00000")
        self.assertEqual((o.description, o.category), ("Regular Meeting", "Public meeting"))
        self.assertEqual(o.source_url, "https://exampletonst.iqm2.com/Citizens/Detail_Meeting.aspx?ID=41")
        self.assertEqual((ctx.items_seen, ctx.parse_errors, len(calls)), (3, 1, 1))
        self.assertTrue(calls[0][0].endswith("?From=12/8/2026&To=4/7/2027&View=List"))

    def test_other_layout(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("Calendar.aspx", "<html>new design</html>")])

    def test_many_broken_links_stay_fast(self):
        page = self.page('<a href="/Citizens/Detail_Meeting.aspx?ID=1' * 20000)
        t0 = dt.datetime.now()
        fetch(self.SRC, [("View=List", page)])
        self.assertLess((dt.datetime.now() - t0).total_seconds(), 3)


class TestOnlyFilters(unittest.TestCase):
    def test_each_level_must_match(self):
        f = es.Filters({"only_title": ["(?i)story", "(?i)craft"]}, {"only_title": ["(?i)kids"], "include_title": ["^Gala"]})
        self.assertEqual([f.keep(t) for t in ("Kids craft", "Kids chess", "Craft", "Gala night")],
                         [True, False, False, True])
        f = es.Filters({}, {"only_category": ["(?i)^family"]})
        self.assertEqual([f.keep("x", c) for c in ("Family fun", "Adults", "")], [True, False, False])

    def test_exclude_still_applies(self):
        f = es.Filters({"exclude_title": ["(?i)full"]}, {"only_title": ["(?i)story"]})
        self.assertFalse(f.keep("Story time (full)"))

    def test_only_venue_in_a_run(self):
        feed = json.dumps([{"id": i, "title": "Story %d" % i, "url": "https://library.example.org/event/%d" % i,
                            "start_date": "2026-12-1%dT10:00:00" % i, "end_date": "2026-12-1%dT11:00:00" % i,
                            "branch": {"1": b}, "program_type": {}} for i, b in ((1, "East Branch"), (2, "West Branch"))])
        env = Env({"https://library.example.org/events/feed/json": feed}, source=[
            {"id": "lib", "name": "Library", "type": "librarycalendar_json", "only_venue": ["(?i)east"],
             "feed_url": "https://library.example.org/events/feed/json"}])
        _rc, counts = env.run()
        self.assertEqual(counts["added"], 1)
        self.assertIn("East Branch", next(iter(env.dav.items.values()))[1])


class TestConfigChecks(unittest.TestCase):
    def test_required_keys(self):
        for typ, keys in es.REQUIRED_KEYS.items():
            with self.assertRaisesRegex(ValueError, "%s needs %s" % (typ, keys[0])):
                load_source({"type": typ})
        self.assertEqual(set(es.REQUIRED_KEYS), set(es.ADAPTERS))

    def test_client_is_a_plain_name(self):
        load_source({"type": "legistar", "client": "exampleton-st"})
        for bad in ("a.example.org/x", "../x", "-x", "a b", 5):
            with self.assertRaisesRegex(ValueError, "client must be"):
                load_source({"type": "legistar", "client": bad})

    def test_filters_are_lists_of_regexes(self):
        ok = {"type": "legistar", "client": "x"}
        load_source(dict(ok, only_venue=["East"], only_category=["a"], only_title=["b"]))
        with self.assertRaisesRegex(ValueError, "only_title must be a list"):
            load_source(dict(ok, only_title="council"))
        with self.assertRaisesRegex(ValueError, "bad regex"):
            load_source(dict(ok, only_title=["("]))
        with self.assertRaisesRegex(ValueError, "calendar 'c' filters: only_title"):
            load_source(ok, filters={"only_title": "x"})


class TestMeetingRun(unittest.TestCase):
    def test_cancelled_meeting_updates_its_entry(self):
        env = Env({}, source=[{"id": "m", "name": "Meetings", "type": "iqm2", "client": "exampletonst"}], filters={})
        url = "https://exampletonst.iqm2.com/Citizens/Calendar.aspx?From=12/8/2026&To=1/12/2028&View=List"
        page = TestIqm2().page(iqm2_row(41, iqm2_tip("MONDAY, DECEMBER 14, 2026  11:00 AM", "Parks Committee")))
        env.web.pages[url] = page
        self.assertEqual(env.run()[1]["added"], 1)
        self.assertEqual(env.run()[1]["unchanged"], 1)
        env.web.pages[url] = page.replace("Scheduled", "Cancelled")
        self.assertEqual(env.run()[1]["updated"], 1)
        text = re.sub(r"\r\n[ \t]", "", next(iter(env.dav.items.values()))[1])
        self.assertIn("SUMMARY:CANCELLED: Parks Committee", text)
        self.assertIn("STATUS:CANCELLED", text)


if __name__ == "__main__":
    unittest.main()
