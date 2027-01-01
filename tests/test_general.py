# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the general source types (json_feed, rss_feed, jsonld_page) and the reader of dates in
plain text. No network: made-up events in the shapes of real feeds.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import re
import unittest

from test_meetings import fetch, load_source
from test_towncal import TZ, Env, es

D, T = dt.date, dt.datetime


class TestTextWhen(unittest.TestCase):
    def test_texts(self):
        day = D(2026, 12, 24)
        for text, want in (
                ("Thursday, December 24, 2026, 10&nbsp;am&nbsp;&ndash;&nbsp;5&nbsp;pm", (T(2026, 12, 24, 10), T(2026, 12, 24, 17))),
                ("Dec 24, 2026, 1 \u2013 2 pm", (T(2026, 12, 24, 13), T(2026, 12, 24, 14))),
                ("Dec. 24, 2026 11 - 1 pm", (T(2026, 12, 24, 11), T(2026, 12, 24, 13))),
                ("Dec 24, 2026 noon to 2 p.m.", (T(2026, 12, 24, 12), T(2026, 12, 24, 14))),
                ("12/24/2026 7:30 PM", (T(2026, 12, 24, 19, 30), None)),
                ("2026-12-24 19:30 - 21:00", (T(2026, 12, 24, 19, 30), T(2026, 12, 24, 21))),
                ("24 December 2026", (day, None)), ("December 24th, 2026: 3 French hens", (day, None)),
                ("Event date: December 24, 2026 \nEvent Time: 09:30 AM - 03:00 PM", (T(2026, 12, 24, 9, 30), T(2026, 12, 24, 15))),
                ("Dec 24, 2026 - Dec 26, 2026", (day, D(2026, 12, 26))),
                ("Dec 24, 2026, 9 am \u2013 Saturday, Dec 26, 2026, 5 pm", (T(2026, 12, 24, 9), T(2026, 12, 26, 17))),
                ("Dec 24, 2026, 10 pm - 1 am", (T(2026, 12, 24, 22), T(2026, 12, 25, 1))),
                ("Dec 24, 2026. Tickets on sale since Nov 1, 2026", (day, None)),
                ("Dec 24, 2026 " + "a long story about the hall " * 4 + "built at 5 pm", (day, None)),
                ("Ongoing through Thursday, December 31, 2026", (None, None))):
            self.assertEqual(es.text_when(text), want, text)
        self.assertEqual(es.text_when("5/6/2027", day_first=True), (D(2027, 6, 5), None))

    def test_no_guessing(self):
        for text in ("", "December 24, 7 pm", "tomorrow", "Feb 30, 2027", "13/13/2027"):
            with self.assertRaises(ValueError, msg=text):
                es.text_when(text)

    def test_any_when(self):
        utc = dt.timezone.utc
        for value, want in ((1798146000000, T.fromtimestamp(1798146000, utc)), (1798146000, T.fromtimestamp(1798146000, utc)),
                            ("20261210", D(2026, 12, 10)), ("20261210T190000Z", T(2026, 12, 10, 19, tzinfo=utc)),
                            ("Thu, 10 Dec 2026 19:00:00 -0500", T(2026, 12, 10, 19, tzinfo=dt.timezone(dt.timedelta(hours=-5)))),
                            ("Dec 10, 2026", D(2026, 12, 10))):
            self.assertEqual(es.any_when(value, {})[0], want, value)
        self.assertEqual(es.any_when("2026-12-10T19:00:00Z", {"times_are_local": True})[0], T(2026, 12, 10, 19))

    def test_whole_days(self):
        m = T(2026, 12, 10)
        for start, end, want in ((m, None, (D(2026, 12, 10), None)), (m, m, (D(2026, 12, 10), D(2026, 12, 10))),
                                 (m, T(2026, 12, 12), (D(2026, 12, 10), D(2026, 12, 11))),
                                 (m, T(2026, 12, 11, 23, 59), (D(2026, 12, 10), D(2026, 12, 11))),
                                 (m, T(2026, 12, 10, 2), (m, T(2026, 12, 10, 2))),
                                 (T(2026, 12, 10, 9), D(2026, 12, 11), (T(2026, 12, 10, 9), None))):
            self.assertEqual(es.whole_days(start, end, TZ), want)


class TestAnyWhenPm(unittest.TestCase):
    def test_pm_is_kept(self):
        for text, start, end in (
                ("Jan 5, 2027 7:00 PM", T(2027, 1, 5, 19), None),
                ("January 5, 2027 7:00 PM", T(2027, 1, 5, 19), None),
                ("Tuesday, January 5, 2027 7:00 PM", T(2027, 1, 5, 19), None),
                ("Jan 5, 2027, 7:00 PM", T(2027, 1, 5, 19), None),
                ("5 Jan 2027 7:00 PM", T(2027, 1, 5, 19), None),
                ("Jan 5, 2027 7:00 p.m.", T(2027, 1, 5, 19), None),
                ("Jan 5, 2027 1:00 PM", T(2027, 1, 5, 13), None),
                ("Jan 5, 2027 12:30 AM", T(2027, 1, 5, 0, 30), None),
                ("Jan 5, 2027 7:00 PM - 9:00 PM", T(2027, 1, 5, 19), T(2027, 1, 5, 21)),
                ("Tue, 5 Jan 2027 7:30 pm - 9:00 pm", T(2027, 1, 5, 19, 30), T(2027, 1, 5, 21))):
            self.assertEqual(es.any_when(text, {}), (start, end), text)

    def test_mail_dates_keep_their_zone(self):
        est, utc = dt.timezone(dt.timedelta(hours=-5)), dt.timezone.utc
        for text, want in (("Tue, 05 Jan 2027 19:00:00 EST", T(2027, 1, 5, 19, tzinfo=est)),
                           ("Tue, 05 Jan 2027 19:00:00 GMT", T(2027, 1, 5, 19, tzinfo=utc)),
                           ("Tuesday, 05-Jan-27 19:00:00 GMT", T(2027, 1, 5, 19, tzinfo=utc)),
                           ("5 Jan 2027 19:00:00 -0500 (EST)", T(2027, 1, 5, 19, tzinfo=est)),
                           ("Tue, 05 Jan 2027 19:00", T(2027, 1, 5, 19)),
                           ("Tue Jan  5 19:00:00 2027", T(2027, 1, 5, 19))):
            self.assertEqual(es.any_when(text, {})[0], want, text)

    def test_seconds_as_text(self):
        self.assertEqual(es.any_when("1798146000", {}), es.any_when(1798146000, {}))
        self.assertEqual(es.any_when("1798146000000", {}), es.any_when(1798146000, {}))

    def test_other_long_numbers_are_no_seconds(self):
        self.assertEqual(es.any_when(20270105, {}), (dt.date(2027, 1, 5), None))       # not the year 1970
        for bad in ("202701051900", 202701051900, "179814600", -1798146000):           # not the year 1976
            with self.assertRaises(ValueError, msg=repr(bad)):
                es.any_when(bad, {})

    def test_rss_and_json_feed(self):
        day = dt.date.today() + dt.timedelta(days=30)
        when = "%s 7:00 PM" % day.strftime("%b %d, %Y")
        item = "<item><title>Council</title><guid>g1</guid><startdate>%s</startdate></item>" % when
        rss = fetch({"type": "rss_feed", "feed_url": "https://x.example/rss"},
                    [("rss", "<rss><channel>%s</channel></rss>" % item)])[0]
        feed = fetch({"type": "json_feed", "feed_url": "https://x.example/e.json",
                      "fields": {"id": "id", "title": "title", "start": "when"}},
                     [("e.json", [{"id": 1, "title": "Council", "when": when}])])[0]
        for occs in (rss, feed):
            self.assertEqual(occs[0].start.hour, 19)


class TestRssSharedLink(unittest.TestCase):
    def test_items_with_one_link_are_all_kept(self):
        day = dt.date.today() + dt.timedelta(days=10)
        items = "".join("<item><title>Event %d</title><link>https://x.example/calendar</link>"
                        "<startdate>%s</startdate></item>" % (n, day + dt.timedelta(days=n)) for n in range(5))
        occs = fetch({"type": "rss_feed", "feed_url": "https://x.example/rss"},
                     [("rss", "<rss><channel>%s</channel></rss>" % items)])[0]
        self.assertEqual(len({o.key for o in occs}), 5)

    def test_a_link_that_becomes_shared_makes_no_second_entry(self):
        url = "https://x.example/rss"

        def feed(*events):
            return "<rss><channel>%s</channel></rss>" % "".join(
                "<item><title>%s</title><link>https://x.example/calendar</link><startdate>2026-12-%02dT19:00:00"
                "</startdate></item>" % ev for ev in events)

        for mirror in (False, True):
            e = Env({url: feed(("Concert", 20))}, mirror_delete=mirror,
                    source=[{"id": "s", "name": "S", "type": "rss_feed", "feed_url": url}])
            self.assertEqual(e.run()[1]["added"], 1)
            for events in ((("Concert", 20), ("Lecture", 21)), (("Concert", 20),)):
                e.web.pages[url] = feed(*events)
                e.run()
                titles = sorted(re.search(r"SUMMARY:(.*)", text).group(1).strip() for _etag, text in e.dav.items.values())
                self.assertEqual(sum("Concert" in t for t in titles), 1, (mirror, titles))


class TestFeedCharacterSet(unittest.TestCase):
    TITLE = "Caf\u00e9 \u201cNo\u00ebl\u201d"

    def title(self, body):
        """The title read from these bytes, through the Fetcher and the whole run."""
        url = "https://x.example/rss"
        e = Env({url: body}, source=[{"id": "s", "name": "S", "type": "rss_feed", "feed_url": url}])
        rc, c = e.run()
        self.assertEqual((rc, c["added"]), (0, 1), e.lines)
        return list(e.dav.items.values())[0][1]

    def test_declared_and_real_character_sets(self):
        def feed(declared):
            return ('<?xml version="1.0"%s?><rss><channel><item><title>%s</title><guid>g</guid><startdate>'
                    '2026-12-20T19:00:00</startdate></item></channel></rss>' % (declared, self.TITLE))

        def enc(name):
            return " encoding='%s'" % name

        for what, body in (("utf-8", feed(enc("utf-8")).encode()),
                           ("no declaration", feed("").encode()),
                           ("windows-1252", feed(enc("windows-1252")).encode("cp1252")),
                           ("ISO-8859-1, as browsers read it", feed(enc("ISO-8859-1")).encode("cp1252")),
                           ("declares ISO-8859-1, is UTF-8", feed(enc("ISO-8859-1")).encode()),
                           ("declares windows-1252, is UTF-8", feed(enc("windows-1252")).encode()),
                           ("utf-16", feed(enc("utf-16")).encode("utf-16")),
                           ("unknown name", feed(enc("x-nonsense")).encode()),
                           ("no text encoding", feed(enc("punycode")).encode())):
            with self.subTest(what):
                self.assertIn(self.TITLE, self.title(body))

    def test_own_link_stays_the_key(self):
        day = dt.date.today() + dt.timedelta(days=10)

        def key(title, when):
            item = ("<item><title>%s</title><link>https://x.example/fair</link>"
                    "<startdate>%s</startdate></item>" % (title, when))
            return fetch({"type": "rss_feed", "feed_url": "https://x.example/rss"},
                         [("rss", "<rss><channel>%s</channel></rss>" % item)])[0][0].key

        self.assertEqual(key("Fair", day), key("Town Fair", day + dt.timedelta(days=1)))


class TestJsonFeed(unittest.TestCase):
    SRC = {"type": "json_feed", "feed_url": "https://data.example/r.json?from={today}&to={horizon}", "fields": {
        "id": "event_id", "title": "name", "start": "start", "end": "end", "venue": ["place", "room"],
        "address": "where.address", "category": "tags", "url": "link", "cancelled": "off", "status": "state",
        "registration_url": "book", "description": ["short", "long"], "all_day": "whole"}}

    def test_fields(self):
        occs, ctx, calls = fetch(self.SRC, [("r.json", [
            {"event_id": 1, "name": "Fair &amp; Fun", "start": "2026-12-10T10:00:00.000", "end": "2026-12-10T12:00:00.000",
             "place": "Green", "room": None, "where": {"address": "1 Elm St"}, "tags": [{"name": "Kids"}, "Arts"],
             "link": "/e/1", "off": "false", "book": "book.example/1", "short": "<b>Hi</b>", "long": "There"},
            {"event_id": 2, "name": "Closed", "start": "2026-12-25T00:00:00.000", "off": True},
            {"event_id": 3, "name": "Walk", "start": "2026-12-11T00:01:00", "whole": "Y", "state": "Postponed"},
            {"event_id": 4, "name": "No day"}, {"event_id": 2, "name": "Same id", "start": "2026-12-26"}, "text"])])
        self.assertEqual((len(occs), ctx.items_seen, ctx.parse_errors), (3, 6, 2))
        self.assertIn("from=2026-12-08&to=2027-04-07", calls[0][0])
        a, b, c = occs
        self.assertEqual((a.key, a.title, a.start.hour, a.end.hour, a.venue, a.address, a.category, a.description),
                         ("src:1", "Fair & Fun", 10, 12, "Green", "1 Elm St", "Kids, Arts", "Hi\n\nThere"))
        self.assertEqual((a.source_url, a.registration_url, a.status), ("https://data.example/e/1", "https://book.example/1", "CONFIRMED"))
        self.assertEqual((b.title, b.start, b.status), ("Closed", None, "CANCELLED"))
        self.assertEqual((c.start, c.status), (None, "POSTPONED"))
        self.assertTrue(any("duplicate_ids" in text for _l, text in ctx.logs))

    def test_open_data_shapes(self):
        arcgis = {"features": [{"attributes": {"NAME": "Market", "DAY": 1797181200000, "FROM_T": "9:30 AM", "TO_T": "1 PM"}},
                               {"attributes": {"NAME": "Market", "DAY": 1797786000000, "FROM_T": "", "TO_T": None}}]}
        src = {"type": "json_feed", "feed_url": "https://gis.example/q", "items": "features", "fields": {
            "title": "attributes.NAME", "start": ["attributes.DAY", "attributes.FROM_T"], "end": ["attributes.DAY", "attributes.TO_T"]}}
        occs, ctx, _c = fetch(src, [("gis.example", arcgis)])
        self.assertEqual(ctx.parse_errors, 0, ctx.logs)
        self.assertEqual([(o.day, o.start and o.start.hour, o.end and o.end.hour) for o in occs],
                         [(D(2026, 12, 13), 9, 13), (D(2026, 12, 20), None, None)])
        self.assertEqual(len({o.key for o in occs}), 2)

    def test_items_must_be_a_list(self):
        for body in ({"error": {"code": 400}}, {"features": None}):
            with self.assertRaises(es.SourceError):
                fetch(dict(self.SRC, items="features"), [("r.json", body)])

    def test_config(self):
        ok = {"type": "json_feed", "feed_url": "https://data.example/x", "fields": {"title": "t", "start": "s"}}
        load_source(ok)
        load_source({**ok, "feed_url": "https://data.example/x?$where=d%3E%27{today}%27&to={horizon}"})
        for bad in ({"fields": {"title": "t"}}, {"fields": {"title": "t", "start": "s", "place": "p"}},
                    {"fields": {"title": "t", "start": []}}, {"fields": {"title": "t", "start": 3}},
                    {"feed_url": "ftp://data.example/x"}, {"feed_url": "https://data.example/{day}"}, {"feed_url": 5},
                    {"site_url": "https://{today}/"}, {"items": 5}):
            with self.assertRaises(ValueError, msg=bad):
                load_source({**ok, **bad})


def rss(*items, head='xmlns:xCal="urn:ietf:params:xml:ns:xcal" xmlns:c="https://t.example/cal"'):
    """An RSS feed with these item bodies."""
    return '\ufeff<?xml version="1.0" encoding="utf-8"?><rss version="2.0" %s><channel><title>Events</title>%s</channel></rss>' % (
        head, "".join("<item>%s</item>" % i for i in items))


class TestRssFeed(unittest.TestCase):
    SRC = {"type": "rss_feed", "feed_url": "https://t.example/feed.xml"}

    def run_feed(self, body, **src):
        """Fetch this feed."""
        return fetch({**self.SRC, **src}, [("feed.xml", body)])

    def test_own_date_fields(self):
        occs, ctx, _c = self.run_feed(rss(
            "<title>Fair</title><guid>g1</guid><link>https://t.example/1</link><category>Fun</category>"
            "<pubDate>Mon, 01 Jun 2026 10:00:00 GMT</pubDate><xCal:dtstart>2026-12-10T19:00:00-05:00</xCal:dtstart>"
            "<xCal:dtend>2026-12-10T21:00:00-05:00</xCal:dtend><xCal:location>Hall</xCal:location>",
            "<title>Office hours</title><link>https://t.example/Calendar.aspx?EID=5</link>"
            "<guid>https://t.example/Calendar.aspx?EID=5/6390</guid><c:EventDates> December 31, 2026 </c:EventDates>"
            "<c:EventTimes>09:30 AM - 03:00 PM</c:EventTimes><c:Location>1 RoadTown, MA</c:Location>"
            "<description>&lt;strong&gt;Event date:&lt;/strong&gt; December 31, 2026 &lt;br&gt;&lt;strong&gt;Location:"
            "&lt;/strong&gt; &lt;br&gt;1 Road&lt;br&gt;Town, MA&lt;br&gt;&lt;strong&gt;Description:&lt;/strong&gt;&lt;br&gt;Come by.</description>",
            "<title>No day</title><link>https://t.example/3</link>"))
        self.assertEqual((len(occs), ctx.items_seen, ctx.parse_errors), (2, 3, 1))
        a, b = occs
        self.assertEqual((a.key, a.start.hour, a.end.hour, a.venue, a.category, a.source_url),
                         ("src:g1", 19, 21, "Hall", "Fun", "https://t.example/1"))
        self.assertEqual((b.start.isoformat(), b.end.hour, b.venue, b.description),
                         ("2026-12-31T09:30:00-05:00", 15, "1 Road, Town, MA", "Come by."))

    def test_edit_stamp_in_the_guid_does_not_change_the_key(self):
        body = "<title>A</title><link>https://t.example/e?EID=5</link><guid>https://t.example/e?EID=5/%d</guid>" \
               "<startdate>2026-12-10</startdate>"
        self.assertEqual(self.run_feed(rss(body % 1))[0][0].key, self.run_feed(rss(body % 2))[0][0].key)

    def test_publishing_date_is_only_used_when_asked(self):
        body = rss("<title>Dec 10, 2026: Concert at Hall 2</title><guid>i1</guid><pubDate>Thu, 10 Dec 2026 19:00:00 -0500</pubDate>",
                   "<title>Dec 11, 2026: Open day</title><guid>i2</guid><pubDate>Fri, 11 Dec 2026 00:00:00 -0500</pubDate>")
        with self.assertRaisesRegex(es.SourceError, "date_from"):
            self.run_feed(body)
        occs, _ctx, _c = self.run_feed(body, date_from="published")
        self.assertEqual([(o.title, o.day.day, o.start and o.start.hour) for o in occs], [("Concert at Hall 2", 10, 19), ("Open day", 11, None)])
        occs, _ctx, _c = self.run_feed(body, date_from="title")
        self.assertEqual([(o.title, o.day.day, o.start) for o in occs], [("Concert at Hall 2", 10, None), ("Open day", 11, None)])

    def test_date_in_the_description(self):
        occs, ctx, _c = self.run_feed(rss(
            "<title>Lab</title><guid>1</guid><description>Thursday, December 10, 2026, 10&amp;nbsp;am - 4 pm &lt;br/&gt;Fun</description>"
            "<category>2026/12/10 (Thu)</category>",
            "<title>Show</title><guid>2</guid><description>Ongoing through Sunday, January 3, 2027 &lt;br/&gt;Fun</description>"),
            date_from="description")
        self.assertEqual(([(o.title, o.start.hour, o.end.hour, o.category) for o in occs], ctx.parse_errors), ([("Lab", 10, 16, "")], 0))

    def test_atom(self):
        body = '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:gd="http://schemas.google.com/g/2005"><entry><id>a1</id>' \
               '<title>Talk</title><link rel="edit" href="https://t.example/edit"/><link href="https://t.example/a1"/>' \
               '<gd:when startTime="2026-12-10T18:00:00-05:00"/><summary>Text</summary></entry></feed>'
        occs, _ctx, _c = self.run_feed(body)
        self.assertEqual([(o.key, o.start.hour, o.source_url, o.description) for o in occs], [("src:a1", 18, "https://t.example/a1", "Text")])

    def test_no_feed(self):
        for body in ("<html><body>moved</body></html>", "404;", '<!DOCTYPE x [<!ENTITY a "b">]><rss><channel/></rss>'):
            with self.assertRaises(es.SourceError, msg=body):
                self.run_feed(body)
        self.assertEqual(self.run_feed(rss())[0], [])


class TestJsonldPage(unittest.TestCase):
    SRC = {"type": "jsonld_page", "page_url": "https://hall.example/events"}

    def page(self, *events):
        """A listing page with one block per event."""
        return "<html>" + "".join('<script type="application/ld+json">%s</script>' % json.dumps(e) for e in events) + "</html>"

    def test_listing(self):
        def ev(name, start, **kw):
            """One event."""
            return {"@type": "MusicEvent", "name": name, "startDate": start, "location": {"name": "Hall"}, **kw}
        occs, ctx, calls = fetch(self.SRC, [("/events", self.page(
            [ev("Duo", "2026-12-10T20:00:00-05:00", url="/e/duo"), ev("Trio", "2026-12-11T20:00:00-05:00", url="/e/trio")],
            {"@type": "Organization", "name": "Hall"}, ev("Duo", "2026-12-10T20:00:00-05:00", url="/e/duo"),
            ev("Bad", "soon", url="/e/bad")))])
        self.assertEqual((len(calls), ctx.items_seen, ctx.parse_errors), (1, 4, 1))
        self.assertEqual([(o.title, o.start.hour, o.website) for o in occs],
                         [("Duo", 20, "https://hall.example/e/duo"), ("Trio", 20, "https://hall.example/e/trio")])

    def test_nested_lists(self):
        def ev(name):
            """One event."""
            return {"@type": "Event", "name": name, "startDate": "2026-12-10T20:00:00-05:00", "url": "/e/" + name}
        page = self.page({"@graph": [{"@type": "ItemList", "itemListElement": [{"@type": "ListItem", "item": ev("One")}]}]},
                         {"@type": "MusicVenue", "events": [ev("Two")]})
        occs, _ctx, _c = fetch(self.SRC, [("/events", page)])
        self.assertEqual([o.title for o in occs], ["One", "Two"])
        self.assertEqual(es.page_jsonld(page), [])                   # an event's own page: only what is its own

    def test_page_without_events(self):
        occs, ctx, _c = fetch(self.SRC, [("/events", "<html></html>")])
        self.assertEqual((occs, ctx.parse_errors, ctx.logs[0][0]), ([], 0, "info"))


if __name__ == "__main__":
    unittest.main()
