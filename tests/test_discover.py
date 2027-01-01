# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for "towncal discover": made-up sites served by a fake transport.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import time
import tomllib
import unittest
import urllib.parse
from unittest import mock

from test_meetings import fetch
from test_towncal import es

SOON = dt.date.today() + dt.timedelta(days=20)
STAMP = "%sT19:00:00" % SOON
FEED = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:a\r\nDTSTART:%s\r\nSUMMARY:Game night\r\nEND:VEVENT\r\n" \
       "END:VCALENDAR\r\n" % SOON.strftime("%Y%m%dT190000")


def discover(url, pages, *options):
    """Run the command on fake pages {address: body}; returns (exit code, sources, output, addresses asked)."""
    calls = []

    def transport(address, headers, timeout, data=None):
        """Serve the pages; everything else is a 404."""
        calls.append(address)
        for part, body in pages.items():
            if address == part or part.endswith("*") and address.startswith(part[:-1]):
                return 200, {}, (body if isinstance(body, str) else json.dumps(body)).encode()
        return 404, {}, b""

    out = io.StringIO()
    with mock.patch.object(es.time, "sleep"), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()) as err:
        rc = es.main(["discover", url, *options], transport=transport)
    text = out.getvalue()
    discover.stderr = err.getvalue()
    sources = tomllib.loads("[[calendar]]\n" + text)["calendar"][0].get("source", [])
    return rc, sources, text, [c for c in calls if not c.endswith("/robots.txt")]


class TestDiscover(unittest.TestCase):
    def test_meeting_portal_linked_from_the_town_page(self):
        meeting = {"EventId": 1, "EventBodyName": "Council", "EventDate": "%sT00:00:00" % SOON, "EventTime": "7:00 PM",
                   "EventLocation": "Hall"}
        rc, src, text, _c = discover("town.example", {
            "https://town.example": '<a href="https://springfield.legistar.com/Calendar.aspx">Meetings</a>',
            "https://webapi.legistar.com/*": [meeting]})
        self.assertEqual((rc, len(src)), (0, 1), text)
        self.assertEqual((src[0]["type"], src[0]["client"], src[0]["id"]), ("legistar", "springfield", "springfield-legistar"))
        self.assertIn("1 entries", text)
        self.assertIn("Council", text)
        self.assertIn("calendar of their own", text)

    def test_home_page_leads_to_the_events_page(self):
        rc, src, text, calls = discover("https://club.example/", {
            "https://club.example/": '<a href="/news">News</a><a href="/style-events.css">x</a><a href="/whats-on">Events</a>',
            "https://club.example/whats-on": '<a href="webcal://club.example/all.ics">Subscribe</a>',
            "https://club.example/all.ics": FEED})
        self.assertEqual((rc, [s["feed_url"] for s in src]), (0, ["https://club.example/all.ics"]), text)
        self.assertNotIn("https://club.example/news", calls)

    def test_platforms_by_page_text(self):
        for page, typ, keys in (
                ('<script>RZ.webspace = "townx"</script><script src="//cms4.revize.com/x.js"></script>', "revize_calendar",
                 {"webspace": "townx", "cms_host": "cms4.revize.com", "base_url": "https://s.example"}),
                ('<link href="/wp-content/plugins/the-events-calendar/x.css">', "tribe_events", {"base_url": "https://s.example"}),
                ('<script>{"x":"https:\\u002F\\u002Fthrillshare-cmsv2.services.thrillshare.com\\u002Fapi\\u002Fv4\\u002Fo\\u002F77\\u002Fcms"}'
                 '</script>', "apptegy", {"organization": 77, "website": "https://s.example/events"}),
                ('<a href="https://www.meetup.com/Exampleton-Hikers/?eventOrigin=x">m</a>', "ics_feed",
                 {"feed_url": "https://www.meetup.com/Exampleton-Hikers/events/ical/"}),
                ('<a href="https://exampleton.campuslabs.com/engage/organizations?x=1">Clubs</a><a href="https://www.campuslabs.com/">c</a>',
                 "ics_feed", {"feed_url": "https://exampleton.campuslabs.com/engage/events.ics"}),
                ('<iframe src="https://openagenda.com/fr/agendas/1234567/embeds/89/events?lang=fr"></iframe>', "ics_feed",
                 {"feed_url": "https://openagenda.com/agendas/1234567/events.v2.ics"}),
                ('<div class="localist-widget">', "localist", {"base_url": "https://s.example"}),
                ('<a href="https://north.bibliocommons.com/events">e</a><a href="https://gateway.bibliocommons.com/x">x</a>',
                 "bibliocommons", {"client": "north"}),
                ('<script>$Trumba.addSpud({ webName: "town-events", spudType : "main" });</script>', "ics_feed",
                 {"feed_url": "https://www.trumba.com/calendars/town-events.ics"}),
                ('<a href="https://lib.libcal.com/calendar?cid=77">c</a>', "libcal",
                 {"base_url": "https://lib.libcal.com"})):
            found = es.find_sources("https://s.example/events", page, lambda u: None, dt.date.today())
            self.assertEqual(found, [(typ, keys)], page)

    def test_the_page_of_an_openagenda_calendar(self):
        page = '<script>{\\"image\\":\\"/agendas/1234567\\",\\"next\\":\\"/agendas/7654321\\"}</script>'
        ics = [("ics_feed", {"feed_url": "https://openagenda.com/agendas/1234567/events.v2.ics"})]
        self.assertEqual(es.find_sources("https://openagenda.com/fr/exampleton", page, lambda u: None, dt.date.today()), ics)
        self.assertEqual(es.find_sources("https://town.example/", page, lambda u: None, dt.date.today()), [])    # not its number

    def test_municode_meetings_by_the_address_alone(self):
        ics = "https://exampleton-ex.municodemeetings.com/calendar/ical/%2A/calendar.ics"
        for url, pages in (("https://exampleton-ex.municodemeetings.com/calendar", {}),
                           ("https://town.example/", {"https://town.example/":
                                                      '<a href="https://exampleton-ex.municodemeetings.com/">Agendas</a>'})):
            rc, src, text, calls = discover(url, {ics: FEED, **pages})
            self.assertEqual((rc, [(s["type"], s["feed_url"]) for s in src]), (0, [("ics_feed", ics)]), text)
            self.assertIn("in a calendar of their own", text)
            self.assertEqual(calls, [*pages, ics])
        self.assertNotIn("in a calendar of their own", discover("https://s.example/all.ics", {"https://s.example/all.ics": FEED})[2])

    def test_events_manager_whole_calendar_before_a_single_event(self):
        page = ('<link href="%s/wp-content/plugins/events-manager/includes/css/events-manager.min.css?ver=7">'
                '<a href="https://club.example/events/fair/ical/">iCal</a><a href="webcal://club.example/events/fair/ical/">+</a>')
        for base in ("https://club.example", "https://club.example/blog", "https://cdn.example"):
            found = es.find_sources("https://club.example/events/", page % base, lambda u: None, dt.date.today())
            root = "https://club.example" if "cdn" in base else base
            self.assertEqual(found[0], ("ics_feed", {"feed_url": root + "/events.ics"}))
        # an optimiser has renamed the plugin's files: its ids and class names are left
        for mark in ('<script id="events-manager-js-extra">var EM = {};</script>', '<div class="em em-view-container" id="em-view-3">',
                     '<div class="em-item-meta-line em-event-date em-event-meta-datetime">'):
            self.assertEqual(es.find_sources("https://club.example/", mark, lambda u: None, dt.date.today()),
                             [("ics_feed", {"feed_url": "https://club.example/events.ics"})], mark)
        # a plugin with a longer name is another one
        self.assertEqual(es.find_sources("https://club.example/", '<link href="/wp-content/plugins/events-manager-x/a.css">',
                                         lambda u: None, dt.date.today()), [])

    def test_civicplus_calendars_get_their_names(self):
        page = '<select><option value=""> - </option><option value="?CID=14">Main &amp; more (2)</option></select>'
        found = es.find_sources("https://town.example/", '<a href="/Calendar.aspx">Calendar</a>',
                                {"https://town.example/Calendar.aspx": page}.get, dt.date.today())
        self.assertEqual(found, [("civicplus_calendar", {"base_url": "https://town.example", "categories": {"14": "Main & more"}})])

    def test_json_answer(self):
        row = {"attributes": {"OBJECTID": 5, "EVENT_NAME": "Fair", "START_DATE": STAMP, "PHONE": "555-0100"}}
        rc, src, text, _c = discover("https://gis.example/q?f=json", {"https://gis.example/q?f=json": {"features": [row]}})
        self.assertEqual((rc, src[0]["items"], src[0]["fields"]), (0, "features", {
            "id": "attributes.OBJECTID", "title": "attributes.EVENT_NAME", "start": "attributes.START_DATE"}), text)
        self.assertNotIn("PHONE", text)

    def test_json_with_a_list_for_each_part_of_a_country(self):
        """The answer of https://www.gov.uk/bank-holidays.json (December 2026), shortened."""
        def part(name, *days):
            return {"division": name, "events": [{"title": t, "date": d, "notes": "", "bunting": True} for t, d in days]}

        url = "https://www.gov.uk/bank-holidays.json"
        body = {"england-and-wales": part("england-and-wales", ("Christmas Day", "2026-12-25"), ("New Year\u2019s Day", "2027-01-01")),
                "scotland": part("scotland", ("Christmas Day", "2026-12-25"), ("2nd January", "2027-01-04")),
                "northern-ireland": part("northern-ireland", ("St Patrick\u2019s Day", "2027-03-17"))}
        found = es.guess_json(url, body)
        self.assertEqual(found, [("json_feed", {"feed_url": url, "items": k + ".events", "fields": {"title": "title", "start": "date"}})
                                 for k in body])
        for (typ, keys), want in zip(found, (["2026-12-25 Christmas Day", "2027-01-01 New Year\u2019s Day"],
                                             ["2026-12-25 Christmas Day", "2027-01-04 2nd January"],
                                             ["2027-03-17 St Patrick\u2019s Day"])):
            occs, ctx, _c = fetch({"type": typ, **keys}, [("bank-holidays", body)])
            self.assertEqual(["%s %s" % (o.day, o.title) for o in occs], want)
            self.assertEqual(ctx.parse_errors, 0)
        soon = {k: part(k, ("Fair in " + k, str(SOON))) for k in body}
        rc, src, text, calls = discover(url, {url: soon})
        self.assertEqual((rc, [x["id"] for x in src], [x["name"] for x in src]), (
            0, ["gov-uk-england-and-wales-json", "gov-uk-scotland-json", "gov-uk-northern-ireland-json"],
            ["www.gov.uk england-and-wales", "www.gov.uk scotland", "www.gov.uk northern-ireland"]), text)
        self.assertEqual([x for x in ("england-and-wales", "scotland", "northern-ireland") if "Fair in " + x not in text], [])
        self.assertEqual(calls, [url], "one look is enough for three lists")

    def test_where_the_list_can_be(self):
        ev = {"name": "Fair", "start_date": STAMP}
        for body, items, title in (
                ([ev], None, "name"), ({"data": {"result": {"rows": [ev]}}}, "data.result.rows", "name"),
                ({"data": [{"events": [ev]}]}, "data.0.events", "name"), ({"meta": {"links": [{"rel": "next"}]}, "rows": [ev]}, "rows", "name"),
                ({"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": None, "properties": ev}]}, "features",
                 "properties.name")):
            rc, src, text, _c = discover("https://d.example/e.json", {"https://d.example/e.json": body})
            self.assertEqual((rc, [(x.get("items"), x["fields"]["title"]) for x in src]), (0, [(items, title)]), text)
        # an event's own lists are no lists of events, and neither is one that lies too deep
        rows = [dict(ev, sessions=[ev]), dict(ev, sessions=[ev])]
        self.assertEqual([k.get("items") for _t, k in es.guess_json("u", {"rows": rows})], ["rows"])
        self.assertEqual(es.guess_json("u", {"a": {"b": {"c": {"d": {"e": [ev]}}}}}), [])
        self.assertEqual(es.guess_json("u", {"a.b": {"c": [ev]}, "": [ev]}), [])

    def test_rss(self):
        item = "<item><title>%s</title><guid>%d</guid><pubDate>%s</pubDate></item>"
        day = SOON.strftime("%a, %d %b %Y 19:00:00 GMT")
        for title, date, want in (("Fair", day, "published"), ("%s: Fair" % SOON.strftime("%b %d, %Y"), "Mon, 01 Jan 2024 10:00:00 GMT", "title")):
            rc, src, text, _c = discover("https://s.example/events.rss", {"https://s.example/events.rss":
                                         "<?xml version='1.0'?><rss><channel>%s</channel></rss>" % (item % (title, 1, date))})
            self.assertEqual((rc, src and src[0]["date_from"]), (0, want), text)
        rc, src, text, _c = discover("https://s.example/events.rss", {"https://s.example/events.rss":
                                     "<rss><channel>%s</channel></rss>" % (item % ("Council votes", 1, "Mon, 01 Jan 2024 10:00:00 GMT"))})
        self.assertEqual((rc, src), (1, []), text)

    def test_a_guess_that_does_not_work_is_said(self):
        rc, src, text, _c = discover("https://s.example/", {"https://s.example/": '<p class="localist">'})
        self.assertEqual((rc, src), (1, []))
        self.assertIn("# localist looked possible, but: status 404", text)
        self.assertIn("nothing found", text)

    def test_every_block_has_its_own_id_and_a_name(self):
        rc, src, text, _c = discover("https://s.example/", {
            "https://s.example/": "".join('<a href="/%s.ics">i</a>' % x for x in "abc"),
            "https://s.example/a.ics": FEED, "https://s.example/b.ics": FEED, "https://s.example/c.ics": FEED})
        self.assertEqual((rc, [s["id"] for s in src]), (0, ["s-example-ics", "s-example-ics-2", "s-example-ics-3"]), text)
        school = tomllib.loads("[[calendar]]\n" + es.toml_source("apptegy", {
            "organization": 7, "website": "https://www.school.example/events"}))["calendar"][0]["source"][0]
        self.assertEqual((school["id"], school["name"]), ("school-example-apptegy", "www.school.example"))

    def test_two_ways_to_the_same_events(self):
        ld = [{"@type": "Event", "name": n, "startDate": STAMP, "url": "/" + n} for n in ("a", "b")]
        rc, src, text, _c = discover("https://s.example/", {
            "https://s.example/": '<a href="/x.ics">i</a><script type="application/ld+json">%s</script>' % json.dumps(ld),
            "https://s.example/x.ics": FEED})
        self.assertEqual((rc, [s["type"] for s in src]), (0, ["ics_feed", "jsonld_page"]), text)
        self.assertIn("2 sources found", text)

    def test_text_from_the_site_cannot_leave_its_place(self):
        feed = FEED.replace("Game night", "Bad \x1b[31m\x9b title")
        page = '<option value="?CID=3">A"\n[global]\n\x1b]0;x\x07</option>'
        _rc, _src, text, _c = discover("https://s.example/x.ics", {"https://s.example/x.ics": feed})
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x9b", text)
        block = es.toml_source("civicplus_calendar", es.find_sources(
            "https://t.example/Calendar.aspx", page, lambda u: None, dt.date.today())[0][1])
        self.assertEqual(list(tomllib.loads("[[calendar]]\n" + block)), ["calendar"])
        self.assertNotIn("\x1b", block)

    def test_librarycalendar_refuses_programs(self):
        """The robots.txt of the platform lets in named search engines only: said plainly, not read."""
        robots = "User-agent: *\nAllow: /core/*.css$\n\nUser-agent: *\nDisallow: /\n\nUser-agent: Examplebot\nDisallow: /user/\n"
        for url, pages in (("https://exam.librarycalendar.com/events", {}),
                           ("https://library.example/", {"https://library.example/":
                                                         '<a href="https://exam.librarycalendar.com/events/month">Events</a>'})):
            rc, src, text, calls = discover(url, {"https://exam.librarycalendar.com/robots.txt": robots, **pages})
            self.assertEqual((rc, src), (1, []))
            self.assertIn("LibraryCalendar lets in only the search engines", text)
            self.assertFalse([c for c in calls if "librarycalendar" in c])
        _rc, _src, text, _calls = discover("https://exam.librarycalendar.com/events", {})      # no robots.txt, no feed
        self.assertNotIn("lets in only", text)

    def test_few_requests_and_robots(self):
        links = "".join('<a href="/events/%d">Event %d</a>' % (i, i) for i in range(50))
        rc, _s, _t, calls = discover("https://s.example/", {"https://s.example/*": links})
        self.assertEqual((rc, len(calls)), (1, es.DISCOVER_PAGES))
        rc, _s, text, calls = discover("https://s.example/", {"https://s.example/robots.txt": "User-agent: *\nDisallow: /",
                                                               "https://s.example/": links})
        self.assertEqual((rc, calls), (1, []))
        self.assertIn("robots.txt disallows", text)
        self.assertIn("could not be read", text)

    def test_short_read_and_empty_calendar_are_said(self):
        row = {"definition": {"title": "Story time", "start": STAMP, "end": STAMP}, "id": "a"}
        page = {"events": {"items": ["a"], "pagination": {"pages": 9}}, "entities": {"events": {"a": row}}}
        _rc, _s, text, calls = discover("https://north.bibliocommons.com/events", {"https://gateway.bibliocommons.com/*": page})
        self.assertIn("at least 3 entries", text)
        self.assertEqual(len(calls), 3)
        rc, _s, text, _c = discover("https://town.legistar.com/", {"https://webapi.legistar.com/*": []})
        self.assertEqual(rc, 0)
        self.assertIn("nothing coming up", text)

    def test_platform_in_the_address_needs_no_page(self):
        meeting = {"EventId": 1, "EventBodyName": "Council", "EventDate": "%sT00:00:00" % SOON, "EventTime": "7:00 PM"}
        rc, src, text, calls = discover("https://springfield.legistar.com/Calendar.aspx", {"https://webapi.legistar.com/*": [meeting]})
        self.assertEqual((rc, len(src), len(calls)), (0, 1, 1), text)

    def test_a_long_pause_is_said(self):
        discover("https://s.example/", {"https://s.example/robots.txt": "User-agent: *\nCrawl-delay: 60\n",
                                        "https://s.example/": "x"})
        self.assertRegex(discover.stderr, "waiting (59|60) seconds")

    def test_bad_arguments(self):
        for args in (["ftp://s.example/"], ["https://"], ["https://s.example/", "--timezone", "Mars/Base"]):
            with self.assertRaises(SystemExit, msg=args):
                es.main(["discover", *args], transport=lambda *a: (404, {}, b""))

    def test_odd_pages_are_quick(self):
        for page in ("<a " + "href='" * 200000, "<a" * 500000, "trumba.addspud({" * 50000, "<option value=" * 100000):
            t0 = time.monotonic()
            es.find_sources("https://s.example/Calendar.aspx", page, lambda u: None, dt.date.today())
            self.assertLess(time.monotonic() - t0, 5, page[:20])


if __name__ == "__main__":
    unittest.main()
