# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the library, university and town source types: Communico, Localist, BiblioCommons and
Revize. No network: made-up events in the shapes of the real platforms.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import unittest
import urllib.parse

from test_meetings import fetch, load_source
from test_towncal import TZ, es


def by_title(occs):
    """The Occs by title (the last one wins)."""
    return {o.title: o for o in occs}


class TestHelpers(unittest.TestCase):
    def test_web_link(self):
        for text, want in (("www.example.org/x", "https://www.example.org/x"), ("example.org", "https://example.org"),
                           ("https://example.org/a", "https://example.org/a"), ("/a/b", ""), ("call us", ""),
                           ("javascript:alert(1)", ""), (None, ""), ("someone@example.org", "")):
            self.assertEqual(es.web_link(text), want, text)
        self.assertEqual(es.web_link("/a/b", "https://town.example"), "https://town.example/a/b")

    def test_day_or_time(self):
        self.assertEqual(es.day_or_time("2027-01-10"), dt.date(2027, 1, 10))
        self.assertEqual(es.day_or_time("2027-01-10T14:30"), dt.datetime(2027, 1, 10, 14, 30))
        self.assertIsNone(es.day_or_time(None))

    def test_config(self):
        for src in ({"type": "communico"}, {"type": "localist"}, {"type": "bibliocommons"},
                    {"type": "bibliocommons", "client": "a/b"}, {"type": "revize_calendar", "base_url": "https://t.example"},
                    {"type": "revize_calendar", "base_url": "https://t.example", "webspace": "a&b"},
                    {"type": "revize_calendar", "base_url": "https://t.example", "webspace": "t",
                     "cms_host": "evil.example"}):
            with self.assertRaises(ValueError, msg=src):
                load_source(src)
        load_source({"type": "revize_calendar", "base_url": "https://t.example", "webspace": "town_t",
                     "cms_host": "cms4.revize.com"})


def communico(ident, title, start, end, **kw):
    """One event the way eeventcaldata answers (every value is a string)."""
    return {"id": str(ident), "recurring_id": "0", "title": title, "sub_title": "", "description": "",
            "long_description": "", "event_start": start, "event_end": end, "location": "Main Library",
            "library": "Main Library", "venues": None, "url": "https://lib.example/event/%s" % ident,
            "tagsArray": ["Storytime"], "agesArray": ["Child"], "allow_reg": "0", "third_party_reg": "0",
            "reg_url": "", "private_event": "0", "changed": None, "changed_reason": None, **kw}


class TestCommunico(unittest.TestCase):
    SRC = {"type": "communico", "base_url": "https://lib.example/"}

    def test_events(self):
        occs, ctx, calls = fetch(self.SRC, [("eeventcaldata", [
            communico(1, "Tales &amp; Tunes", "2026-12-10 10:30:00", "2026-12-10 11:00:00", venues="Story Room",
                      description="Short text", long_description="<p>Songs and <b>books</b>.</p>",
                      allow_reg="1", registrants="7", event_contact="Pat Example"),
            communico(2, "Library Closed", "2026-12-25 00:00:00", "2026-12-25 23:59:00", tagsArray=[], agesArray=[]),
            communico(3, "Chess", "2026-12-11 17:00:00", "2026-12-11 18:00:00", changed="Cancelled",
                      changed_reason="Snow"),
            communico(4, "Staff day", "2026-12-12 09:00:00", "2026-12-12 10:00:00", private_event="1"),
            communico(5, "Bad", "soon", "")])])
        self.assertEqual((len(occs), ctx.items_seen, ctx.parse_errors), (3, 5, 1))
        o = by_title(occs)
        t = o["Tales & Tunes"]
        self.assertEqual((t.start.isoformat(), t.venue, t.category, t.registration_url),
                         ("2026-12-10T10:30:00-05:00", "Main Library - Story Room", "Storytime", "https://lib.example/event/1"))
        self.assertEqual(t.description, "Short text\n\nSongs and books.")
        self.assertIn("Ages: Child.", t.notes)
        self.assertNotIn("Pat Example", repr(t))
        self.assertEqual((o["Library Closed"].start, o["Library Closed"].day), (None, dt.date(2026, 12, 25)))
        self.assertEqual((o["Chess"].status, o["Chess"].notes), ("CANCELLED", ["Ages: Child.", "Changed: Snow"]))
        ask = json.loads(urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0][0]).query)["req"][0])
        self.assertEqual((ask["date"], ask["days"]), ("2026-12-08", 61))

    def test_filters_see_ages_and_types(self):
        page = [("eeventcaldata", [communico(1, "A", "2026-12-10 10:00:00", "2026-12-10 11:00:00"),
                                   communico(2, "B", "2026-12-10 10:00:00", "2026-12-10 11:00:00", agesArray=["Adult"])])]
        occs, _ctx, _c = fetch(self.SRC, page, filters={"exclude_category": ["Adult"]})
        self.assertEqual([o.title for o in occs], ["A"])

    def test_no_list_is_an_error(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("eeventcaldata", {"error": "x"})])
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("eeventcaldata", "<html>moved</html>")])


def localist(ident, title, start, end=None, all_day=False, **kw):
    """One entry of the Localist answer: an event with one instance."""
    return {"event": {"id": 9, "title": title, "localist_url": "https://cal.example/event/x", "url": None,
                      "location_name": "Hall 2", "room_number": "Room 5", "address": "1 College Way", "status": "live",
                      "private": False, "experience": "inperson", "description": "<p>Talk</p>", "free": True,
                      "ticket_cost": "", "ticket_url": None,
                      "filters": {"event_types": [{"name": "Lecture", "id": 1}],
                                  "event_target_audience": [{"name": "Public", "id": 2}]},
                      "custom_fields": {"contact_email": "staff@cal.example"},
                      "event_instances": [{"event_instance": {"id": ident, "event_id": 9, "start": start, "end": end,
                                                              "all_day": all_day}}], **kw}}


class TestLocalist(unittest.TestCase):
    SRC = {"type": "localist", "base_url": "https://cal.example"}

    def test_pages_and_fields(self):
        one = {"events": [localist(11, "Talk", "2026-12-10T18:00:00-05:00", "2026-12-10T19:00:00-05:00",
                                   url="talks.example/x"),
                          localist(12, "Talk", "2026-12-17T18:00:00-05:00")],
               "page": {"current": 1, "size": 100, "total": 2}}
        two = {"events": [localist(13, "Exhibit", "2026-12-10T00:00:00-05:00", all_day=True, status="canceled"),
                          localist(14, "Webinar", "2026-12-11T12:00:00-08:00", experience="virtual", location_name="",
                                   room_number="", free=False, ticket_cost="$5", ticket_url="https://t.example/buy"),
                          localist(15, "Board", "2026-12-11T12:00:00-05:00", private=True), {"event": {}}],
               "page": {"current": 2, "size": 100, "total": 2}}
        occs, ctx, calls = fetch(self.SRC, [("page=1", one), ("page=2", two)])
        self.assertEqual((len(occs), len(calls), ctx.items_seen, ctx.parse_errors), (4, 2, 6, 1))
        self.assertEqual([o.key for o in occs], ["src:11", "src:12", "src:13", "src:14"])
        t = occs[0]
        self.assertEqual((t.venue, t.category, t.cost, t.website, t.source_url),
                         ("Hall 2 - Room 5", "Lecture", "Free", "https://talks.example/x", "https://cal.example/event/x"))
        self.assertNotIn("staff@", repr(occs))
        self.assertEqual((occs[2].start, occs[2].status), (None, "CANCELLED"))
        self.assertEqual((occs[3].venue, occs[3].cost, occs[3].registration_url, occs[3].start.utcoffset()),
                         ("Online", "$5", "https://t.example/buy", dt.timedelta(hours=-5)))
        self.assertIn("start=2026-12-08&end=2027-02-06", calls[0][0])

    def test_page_cap_is_logged(self):
        page = {"events": [], "page": {"total": 9}}
        _o, ctx, calls = fetch(dict(self.SRC, max_pages=2), [("events?", page)])
        self.assertEqual((len(calls), len(ctx.logs)), (2, 1))

    def test_audience_filter(self):
        page = {"events": [localist(1, "A", "2026-12-10T18:00:00-05:00")], "page": {"total": 1}}
        occs, _ctx, _c = fetch(self.SRC, [("events?", page)], filters={"exclude_category": ["Public"]})
        self.assertEqual(occs, [])

    def test_no_list(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("events?", {"status": "off"})])


def biblio(events, page=1, pages=1):
    """A BiblioCommons answer: ids in "events", everything else in "entities"."""
    return {"events": {"items": list(events), "pagination": {"count": 9, "page": page, "pages": pages, "limit": 50}},
            "entities": {"events": {i: {"id": i, "isFull": True, "numberRegistered": 12, "definition": d}
                                    for i, d in events.items() if d is not None},
                         "locations": {"3": {"id": "3", "name": "North Branch", "address": {
                             "number": "12", "street": "Elm Street", "city": "Springfield", "state": "MA", "zip": "01101"}}},
                         "places": {"p1": {"id": "p1", "name": "City Park"}},
                         "eventTypes": {"t1": {"id": "t1", "name": "Book Clubs"}},
                         "eventAudiences": {"a1": {"id": "a1", "name": "Adults"}}}}


def book_club(title, start, end, **kw):
    """One "definition" of a BiblioCommons event."""
    return {"title": title, "start": start, "end": end, "description": "<p>Read.</p>", "branchLocationId": "3",
            "nonBranchLocationId": None, "locationDetails": "Room 2", "audienceIds": ["a1"], "typeIds": ["t1"],
            "languageIds": [], "programId": None, "registrationInfo": {"provider": None}, "isCancelled": False,
            "contact": {"name": "Pat Example"}, **kw}


class TestBiblioCommons(unittest.TestCase):
    SRC = {"type": "bibliocommons", "client": "springfield"}

    def test_events(self):
        one = biblio({"e1": book_club("Book Club", "2026-12-10T14:30", "2026-12-10T15:30",
                                      registrationInfo={"provider": "BIBLIO_EVENTS"}),
                      "e2": book_club("Games", "2026-12-11", "2026-12-11", isCancelled=True)}, 1, 2)
        two = biblio({"e3": book_club("Walk", "2026-12-12T09:00", None, branchLocationId=None, locationDetails=None,
                                      nonBranchLocationId="p1"), "e4": None}, 2, 2)
        occs, ctx, calls = fetch(self.SRC, [("page=1&", one), ("page=2&", two)])
        self.assertEqual((len(occs), len(calls), ctx.items_seen, ctx.parse_errors), (3, 2, 4, 1))
        o = by_title(occs)
        c = o["Book Club"]
        self.assertEqual((c.start.isoformat(), c.venue, c.address, c.category),
                         ("2026-12-10T14:30:00-05:00", "North Branch - Room 2",
                          "12 Elm Street, Springfield, MA 01101", "Book Clubs"))
        self.assertEqual((c.source_url, c.registration_url), ("https://springfield.bibliocommons.com/events/e1",) * 2)
        self.assertNotIn("Pat Example", repr(occs))
        self.assertEqual((o["Games"].start, o["Games"].status), (None, "CANCELLED"))
        self.assertEqual((o["Walk"].venue, o["Walk"].end), ("City Park", None))
        self.assertIn("startDate=2026-12-08&endDate=2027-01-07", calls[0][0])

    def test_unexpected_answers(self):
        for body in ([], {"events": None}, {"events": {"items": []}, "entities": {}}):
            with self.assertRaises(es.SourceError, msg=body):
                fetch(self.SRC, [("events?", body)])


def revize(ident, title, start, end="", **kw):
    """One event of the Revize calendar plugin (texts are percent-encoded)."""
    return {"id": str(ident), "rid": str(ident), "title": title, "primary_calendar_name": "Meetings", "start": start,
            "end": end, "url": "", "location": "", "desc": "", "color": "#123456", **kw}


class TestRevize(unittest.TestCase):
    SRC = {"type": "revize_calendar", "base_url": "https://town.example", "webspace": "townexample"}

    def test_events(self):
        rule = "DTSTART:20261001T150000\nRDATE:20261001T150000\nRRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=TH;" \
               "UNTIL=20261231T000000\nEXDATE:20261224T150000"
        occs, ctx, calls = fetch(self.SRC, [("calendar_data_handler.php", [
            revize(1, "Council", "2026-12-10T19:00:00", "2026-12-10T21:00:00", location="Town Hall",
                   desc="%3Cp%3EAgenda%20%26amp%3B%20more%3C%2Fp%3E", url="town.example/agenda"),
            revize(2, "Offices closed", "2026-12-25T00:00:00", allDay=True),
            revize(3, "Market, winter", "2026-10-01T15:00:00", "2026-10-01T19:00:00", rrule=rule),
            revize(4, "Old", "2021-01-05T10:00:00"), revize(5, "Bad", "2026-12-10T19:00:00", rrule="RRULE:FREQ=HOURLY"),
            revize(6, "Last weekday", "2026-12-31T00:00:00", allDay=True,
                   rrule="RRULE:FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=2")])])
        self.assertEqual((ctx.items_seen, ctx.parse_errors), (6, 1), ctx.logs)
        c = by_title(occs)["Council"]
        self.assertEqual((c.venue, c.description, c.website, c.category),
                         ("Town Hall", "Agenda & more", "https://town.example/agenda", "Meetings"))
        self.assertEqual([(o.key, o.start.hour, o.end.hour) for o in occs if o.title == "Market, winter"],
                         [("src:3/20261210", 15, 19), ("src:3/20261217", 15, 19)])
        self.assertEqual([o.day for o in occs if o.start is None],
                         [dt.date(2026, 12, 25), dt.date(2026, 12, 31), dt.date(2027, 1, 29)])
        self.assertEqual({o.source_url for o in occs}, {"https://town.example/agenda", "https://town.example/"})
        self.assertIn("webspace=townexample&relative_revize_url=//cms6.revize.com", calls[0][0])

    def test_no_list(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("calendar_data", {"x": 1})])



class TestRecDesk(unittest.TestCase):
    SRC = {"type": "recdesk", "client": "exampleton"}

    @staticmethod
    def item(**more):
        """One calendar item in the platform's form."""
        return {"EventId": 7, "EventScheduleId": 1, "EventType": "P", "EventName": "Yoga (Hall A)", "FacilityName": "Hall A",
                "MemberId": 0, "MemberName": None, "Description": None, "IsPrivate": False, "AllDay": False,
                "StartTimeISO8601": "2026-12-10T08:30:00Z", "EndTimeISO8601": "2026-12-10T09:30:00Z", **more}

    def run_items(self, *items, **src):
        """The adapter over these items."""
        return fetch({**self.SRC, **src}, [("GetCalendarItems", {"Events": list(items)})])

    def test_program(self):
        occs, ctx, calls = self.run_items(self.item(), self.item(EventScheduleId=2, StartTimeISO8601="2026-12-17T08:30:00Z",
                                                                 EndTimeISO8601="2026-12-17T08:30:00Z"))
        self.assertEqual(ctx.parse_errors, 0)
        a, b = occs
        self.assertEqual((a.title, a.venue, a.day.isoformat(), a.start.strftime("%H:%M %z"), a.end.strftime("%H:%M")),
                         ("Yoga", "Hall A", "2026-12-10", "08:30 -0500", "09:30"))
        self.assertEqual(a.source_url, "https://exampleton.recdesk.com/Community/Program/Detail?programId=7")
        self.assertIsNone(b.end)
        self.assertNotEqual(a.key, b.key)
        asked = json.loads(calls[0][2])
        self.assertEqual((len(calls), asked["startDate"], asked["endDate"]), (1, "12/8/2026", "2/6/2027"))

    def test_no_place_and_all_day(self):
        occs, _ctx, _c = self.run_items(self.item(EventName="Camp (-None Specified-)", FacilityName="-None Specified-", AllDay=True))
        self.assertEqual((occs[0].title, occs[0].venue, occs[0].start), ("Camp", "", None))

    def test_bookings_and_private_items_stay_out(self):
        rent = self.item(EventType="R", EventName="A family party", EventId=8)
        items = [self.item(), rent, self.item(EventId=9, IsPrivate=True), self.item(EventId=10, MemberName="A Person"),
                 self.item(EventId=11, MemberId=5)]
        occs, ctx, _c = self.run_items(*items)
        self.assertEqual(([o.title for o in occs], ctx.parse_errors), (["Yoga"], 0))
        self.assertRegex(ctx.logs[-1][1], r"^recdesk_skipped source=src types=\[P:3 R:1\]")
        self.assertNotIn("Person", str(ctx.logs))
        occs, _ctx, _c = self.run_items(*items, event_types=["P", "R"])
        self.assertEqual([o.title for o in occs], ["Yoga", "A family party"])

    def test_bad_answers(self):
        with self.assertRaises(es.SourceError):          # the "organization not found" page is HTML
            fetch(self.SRC, [("GetCalendarItems", "<html>Not Found</html>")])
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("GetCalendarItems", {"x": 1})])
        occs, ctx, _c = self.run_items(self.item(StartTimeISO8601="soon"), {"EventId": 1}, self.item())
        self.assertEqual((len(occs), ctx.parse_errors), (1, 2))

    def test_config(self):
        load_source(self.SRC)
        for bad in ({"client": "a.b"}, {"event_types": "P"}, {"event_types": [1]}):
            with self.assertRaises(ValueError, msg=bad):
                load_source({**self.SRC, **bad})


class TestApptegy(unittest.TestCase):
    SRC = {"type": "apptegy", "organization": 77, "website": "https://school.example.org/events"}

    @staticmethod
    def item(ident=1, **more):
        """One event in the platform's form."""
        return {"id": ident, "title": "Board Meeting", "venue": "1 Main St", "address": "1 Main St", "city_state": "", "zip": "",
                "description": "<p>All are <b>welcome</b></p>", "start_at": "2027-01-11T18:00:00.000-05:00",
                "end_at": "2027-01-11T18:30:00.000-05:00", "all_day": False, "filter_name": [], **more}

    @staticmethod
    def page(items, more=False):
        """One page of the API."""
        return {"events": items, "meta": {"links": {"next": "https://x.example.org/?page_no=2" if more else None}}}

    def test_event(self):
        occs, ctx, calls = fetch(self.SRC, [("page_no=1", self.page([self.item()]))])
        o = occs[0]
        self.assertEqual((o.title, o.start.isoformat(), o.end.strftime("%H:%M"), o.venue, o.address, o.description, o.source_url),
                         ("Board Meeting", "2027-01-11T18:00:00-05:00", "18:30", "", "1 Main St", "All are welcome",
                          "https://school.example.org/events"))
        self.assertEqual((len(calls), ctx.parse_errors), (1, 0))

    def test_the_offset_counts_unless_times_are_local(self):
        item = self.item(start_at="2027-01-11T18:00:00.000-06:00", end_at=None)
        for extra, want in (({}, "2027-01-11T19:00:00-05:00"), ({"times_are_local": True}, "2027-01-11T18:00:00-05:00")):
            occs, _ctx, _c = fetch({**self.SRC, **extra}, [("page_no", self.page([item]))])
            self.assertEqual((occs[0].start.astimezone(TZ).isoformat(), occs[0].end), (want, None), extra)

    def test_all_day_span_and_cancelled(self):
        break_ = self.item(2, title="Winter Break", all_day=True, start_at="2026-12-21T00:00:00.000-05:00",
                           end_at="2026-12-23T00:00:00.000-05:00")
        occs, _ctx, _c = fetch(self.SRC, [("page_no", self.page([break_, self.item(3, title="Canceled: Robotics")]))])
        self.assertEqual([o.day.day for o in occs], [21, 22, 23, 11])
        self.assertEqual((occs[0].start, occs[3].status), (None, "CANCELLED"))

    def test_pages_stop_after_the_last_day(self):
        far = self.item(3, start_at="2027-12-01T18:00:00.000-05:00", end_at=None)
        occs, ctx, calls = fetch({**self.SRC, "days_ahead": 60}, [("page_no=1", self.page([self.item()], True)),
                                                                  ("page_no=2", self.page([self.item(2), far], True))])
        self.assertEqual((len(occs), len(calls), ctx.parse_errors), (2, 2, 0))
        _o, ctx, calls = fetch({**self.SRC, "max_pages": 2}, [("page_no", self.page([self.item()], True))])
        self.assertEqual(len(calls), 2)
        self.assertIn("page_cap", ctx.logs[-1][1])

    def test_school_filter(self):
        items = [self.item(1, filter_name=["High School"]), self.item(2, filter_name=["Middle School"])]
        occs, _ctx, _c = fetch({**self.SRC, "only_category": ["(?i)high school"]}, [("page_no", self.page(items))])
        self.assertEqual(len(occs), 1)

    def test_bad_answers(self):
        for bad in ({"x": 1}, [], {"events": [], "meta": None}):
            with self.assertRaises(es.SourceError, msg=bad):
                fetch(self.SRC, [("page_no", bad)])
        occs, ctx, _c = fetch(self.SRC, [("page_no", self.page([{"id": 5}, self.item()]))])
        self.assertEqual((len(occs), ctx.parse_errors), (1, 1))
        for bad in ("77", 0, True, 1.5):
            with self.assertRaises(ValueError, msg=bad):
                load_source({**self.SRC, "organization": bad})
        load_source(self.SRC)


class TestLibCal(unittest.TestCase):
    SRC = {"type": "libcal", "base_url": "https://exampleton.libcal.com"}

    @staticmethod
    def item(ident="1", **more):
        """One event in the platform's form."""
        return {"id": ident, "title": "Knitting 101", "description": "<p>Learn &amp; knit</p>", "startdt": "2026-12-26 10:00:00",
                "enddt": "2026-12-26 11:30:00", "all_day": False, "url": "https://exampleton.libcal.com/event/" + ident,
                "location": "Fab Lab", "campus": "Main Library", "audiences": [{"id": 5, "name": "Adult"}],
                "categories": "Workshop, STEAM", "calendar": "Public Events", "online_event": False, "org": "Staff Person",
                "presenter": "Some Person", "seats": 4, "seatsleft": 3, **more}

    @staticmethod
    def page(items, total=None):
        """One page of the list."""
        return {"total_results": len(items) if total is None else total, "perpage": 48, "status": 1, "results": items}

    def test_event(self):
        occs, ctx, calls = fetch(self.SRC, [("calendar/list?c=-1&", self.page([self.item()]))])
        o = occs[0]
        self.assertEqual((o.title, o.start.isoformat(), o.end.strftime("%H:%M"), o.venue, o.category, o.description, o.notes),
                         ("Knitting 101", "2026-12-26T10:00:00-05:00", "11:30", "Main Library - Fab Lab", "Workshop, STEAM",
                          "Learn & knit", ["For: Adult"]))
        self.assertEqual((o.source_url, len(calls), ctx.parse_errors), ("https://exampleton.libcal.com/event/1", 1, 0))
        self.assertNotIn("Person", repr(o))

    def test_nothing_that_changes_daily(self):
        a, b = (fetch(self.SRC, [("list", self.page([self.item(seatsleft=n, seatsleft_text="%d seats left" % n)]))])[0]
                for n in (3, 0))
        self.assertEqual(a, b)

    def test_all_day_online_cancelled(self):
        items = [self.item("1", all_day=True, startdt="2026-12-28 00:00:00", enddt="2026-12-30 23:59:59"),
                 self.item("2", title="[Cancelled] Chess", campus="", location="", online_event=True)]
        occs, _ctx, _c = fetch(self.SRC, [("list", self.page(items))])
        self.assertEqual([o.day.day for o in occs], [28, 29, 30, 26])
        self.assertEqual((occs[0].start, occs[3].status, occs[3].venue), (None, "CANCELLED", "Online"))
        occs, _ctx, _c = fetch(self.SRC, [("list", self.page([self.item(location="Main Library, Room 2"), self.item("4", location="")]))])
        self.assertEqual([o.venue for o in occs], ["Main Library, Room 2", "Main Library"])

    def test_pages(self):
        far = self.item("3", startdt="2027-06-01 10:00:00", enddt="2027-06-01 11:00:00")
        occs, _ctx, calls = fetch(self.SRC, [("page=1", self.page([self.item()], 200)), ("page=2", self.page([self.item("2"), far], 200))])
        self.assertEqual((len(occs), len(calls)), (2, 2))
        _o, ctx, calls = fetch({**self.SRC, "max_pages": 3}, [("page=", self.page([self.item()], 500))])
        self.assertEqual(len(calls), 3)
        self.assertIn("page_cap", ctx.logs[-1][1])

    def test_one_calendar_and_filters(self):
        _o, _ctx, calls = fetch({**self.SRC, "calendar_id": 7052}, [("c=7052&", self.page([]))])
        self.assertEqual(len(calls), 1)
        items = [self.item("1"), self.item("2", audiences=[{"name": "Children"}])]
        occs, _ctx, _c = fetch({**self.SRC, "exclude_category": ["(?i)children"]}, [("list", self.page(items))])
        self.assertEqual(len(occs), 1)

    def test_bad_answers(self):
        for bad in ("<html>", [], {"results": None}, {"results": [self.item()]}):
            with self.assertRaises(es.SourceError, msg=bad):
                fetch(self.SRC, [("list", bad)])
        occs, ctx, _c = fetch(self.SRC, [("list", self.page([{"id": "5"}, self.item()]))])
        self.assertEqual((len(occs), ctx.parse_errors), (1, 1))
        load_source({**self.SRC, "calendar_id": 7})
        for bad in ("7", True):
            with self.assertRaises(ValueError):
                load_source({**self.SRC, "calendar_id": bad})


class TestAssabet(unittest.TestCase):
    SRC = {"type": "assabet", "client": "exampletonlibrary"}
    BASE = "https://exampletonlibrary.assabetinteractive.com/calendar/"

    def page(self, *events):
        """A month's page; events: (name, date, more keys)."""
        return "".join('<script type="application/ld+json">%s</script>' % json.dumps({
            "@type": "Event", "name": name, "startDate": day, "endDate": day, "doorTime": "18:00:00", "duration": "PT5400S",
            "url": self.BASE + name.lower().replace(" ", "-") + "/", "description": "Bring yarn. &amp;nbsp;Free.",
            "location": [{"@type": "Place", "name": "Room 1", "address": "1 Main St"}], **more}) for name, day, more in events)

    def test_months_and_times(self):
        occs, ctx, calls = fetch({**self.SRC, "days_ahead": 30}, [
            ("2026-december", self.page(("Knit &amp; chat", "2026-12-10", {}), ("Past", "2026-12-01", {}))),
            ("2027-january", self.page(("Knit &amp; chat", "2026-12-10", {}), ("Late", "2027-01-30", {}), ("Chess", "2027-01-05", {})))])
        self.assertEqual([c[0] for c in calls], [self.BASE + "2026-december/", self.BASE + "2027-january/"])
        self.assertEqual([(o.title, o.start.isoformat(), o.end.strftime("%H:%M"), o.venue) for o in occs],
                         [("Knit & chat", "2026-12-10T18:00:00-05:00", "19:30", "Room 1"),
                          ("Chess", "2027-01-05T18:00:00-05:00", "19:30", "Room 1")])
        self.assertNotIn("nbsp", occs[0].description)
        self.assertEqual(ctx.parse_errors, 0)

    def test_without_times(self):
        occs, _ctx, _c = fetch({**self.SRC, "days_ahead": 10}, [("2026-december", self.page(
            ("Closed", "2026-12-10", {"doorTime": None, "duration": None}), ("Open end", "2026-12-11", {"duration": "PT0S"}),
            ("Odd", "2026-12-12", {"doorTime": "evening", "duration": "soon"})))])
        self.assertEqual([(o.title, o.start and o.start.hour, o.end) for o in occs],
                         [("Closed", None, None), ("Open end", 18, None), ("Odd", None, None)])

    def test_empty_page_and_config(self):
        occs, ctx, _c = fetch({**self.SRC, "days_ahead": 10}, [("december", "<html>nothing</html>")])
        self.assertEqual((occs, ctx.logs[-1][1].split()[0]), ([], "no_event_data"))
        load_source(self.SRC)
        with self.assertRaises(ValueError):
            load_source({**self.SRC, "client": "a/b"})

if __name__ == "__main__":
    unittest.main()
