# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""What website and site_url do, for every source type that has them: the link of an entry, its line
"Website:", and its link under "Source:". No network: the made-up answers of the other tests.

Run:  python3 -m unittest discover -s tests
"""
import dataclasses
import re
import unittest
from unittest import mock

import test_community as community           # not its test classes by name: they would run here again
import test_councils as councils
import test_meetings as meetings
from test_community import biblio, book_club, communico, localist, revize
from test_config_keys import NO_DESCRIPTION, read
from test_faults import sources
from test_general import rss
from test_ics_feed import feed, vevent
from test_meetings import clerk, escribe, fetch, iqm2_row, iqm2_tip, legistar
from test_old_keys import Case
from test_own_key import answer, event
from test_sports import mlb, nhl
from test_towncal import cp_li, cp_page, es

WEB, SITE = "https://web.example/events", "https://site.example/"
OWN = "https://own.example/1"
NPS = "https://www.nps.gov/planyourvisit/event-details.htm?id="
WEEKLY = "DTSTART:20261210T190000\nRRULE:FREQ=WEEKLY;COUNT=2"

# For each type: (what the source gives, its answer, the link that it then has). The link is None when there is none.
# Types where an event can have a page of its own, which goes before website
PAGE_FIRST = {
    "civicplus_calendar": [("a page", [("month=", cp_page({25: [cp_li(1, "Fair", "December 12, 2026, 3:00 PM - 8:00 PM")]}))],
                            "https://town.example/Calendar.aspx?EID=1")],
    "legistar": [("a page", [("/events?", [legistar(1, "Council", "2026-12-10", EventInSiteURL=OWN)])], OWN),
                 ("no page", [("/events?", [legistar(1, "Council", "2026-12-10", EventInSiteURL=None)])], None)],
    "escribe": [("a page", [("GetCalendarMeetings", {"d": [
        escribe("a1", "Council", "2026/12/10 09:30:00", "2026/12/10 10:30:00")]})],
        "https://pub-exampleton.escribemeetings.com/Meeting.aspx?Id=a1&lang=English")],
    "iqm2": [("a page", [("Calendar.aspx", meetings.TestIqm2("page").page(
        iqm2_row(1, iqm2_tip("Thursday, December 10, 2026 7:00 PM", "Council"))))],
        "https://exampleton.iqm2.com/Citizens/Detail_Meeting.aspx?ID=1")],
    "communico": [("a page", [("eeventcaldata", [communico(1, "Fair", "2026-12-10 19:00:00", "2026-12-10 20:00:00", url=OWN)])], OWN),
                  ("no page", [("eeventcaldata", [communico(1, "Fair", "2026-12-10 19:00:00", "2026-12-10 20:00:00", url="")])],
                   "https://lib.example/event/1")],
    "bibliocommons": [("a page", [("page=1", biblio({"e1": book_club("Novels", "2026-12-10T19:00", "2026-12-10T20:00")}))],
                       "https://exampleton.bibliocommons.com/events/e1")],
    "libcal": [("a page", [("calendar/list", community.TestLibCal.page([community.TestLibCal.item(url=OWN)]))], OWN),
               ("no page", [("calendar/list", community.TestLibCal.page([community.TestLibCal.item(url="")]))], None)],
    "recdesk": [("a program", [("GetCalendarItems", {"Events": [community.TestRecDesk.item()]})],
                 "https://exampleton.recdesk.com/Community/Program/Detail?programId=7"),
                ("a booking", [("GetCalendarItems", {"Events": [community.TestRecDesk.item(EventType="R")]})],
                 "https://exampleton.recdesk.com/Community/Calendar")],
    "myrec": [("a page", [("GetCalendarPublic", [councils.myrec()])],
               "https://exampleton.myrec.com/info/activities/program_details.aspx?ProgramID=31")],
    "mobilize": [("a page", [("/events", {"data": [councils.mobilize(1, browser_url=OWN)]})], OWN),
                 ("no page", [("/events", {"data": [councils.mobilize(1, browser_url=None)]})], None)],
    "boardbook": [("an agenda", [("Organization/40", councils.board_page(councils.board_row(1)))],
                   "https://meetings.boardbook.org/Public/Agenda/40?meeting=1"),
                  ("no agenda", [("Organization/40", councils.board_page(councils.board_row(1, agenda=False)))],
                   "https://meetings.boardbook.org/Public/Organization/40")],
    "mlb_schedule": [("a page", [("schedule?", {"dates": [{"games": [mlb(1, "2026-12-10T23:00:00Z", "2026-12-10")]}]})],
                      "https://www.mlb.com/gameday/1")],
    "nhl_schedule": [("a page", [("club-schedule", {"games": [nhl(1, "2026-12-10T23:00:00Z", "2026-12-10")]})],
                      "https://www.nhl.com/gamecenter/lak-vs-hil/1"),
                     ("no page", [("club-schedule", {"games": [nhl(1, "2026-12-10T23:00:00Z", "2026-12-10", gameCenterLink=None)]})],
                      "https://www.nhl.com/schedule")],
    "json_feed": [("a link", [("e.json", [{"id": 1, "t": "Fair", "s": "2026-12-10", "u": OWN}])], OWN),
                  ("no link", [("e.json", [{"id": 1, "t": "Fair", "s": "2026-12-10"}])], None)],
    "rss_feed": [("a link", [("rss", rss("<title>Fair</title><link>%s</link><startdate>2026-12-10</startdate>" % OWN))], OWN),
                 ("no link", [("rss", rss("<title>Fair</title><guid>1</guid><startdate>2026-12-10</startdate>"))], None)],
}
# The cases above where the link is a page for many events, so that website goes before it
NOT_ITS_OWN = {("recdesk", "a booking"), ("boardbook", "no agenda"), ("nhl_schedule", "no page")}
# Types whose events never have a page: website is the link of every entry
NO_PAGE = {
    "civicclerk": [("the portal", [("/Events?", {"value": [clerk(1, "Council", "2026-12-10T19:00:00Z")]})],
                    "https://exampleton.portal.civicclerk.com/")],
    "oparl": [("the town's page", councils.oparl_pages([councils.meeting(1)]), "https://www.example.org/rat")],
    "apptegy": [("never a page", [("page_no", community.TestApptegy.page([community.TestApptegy.item()]))], None)],
}
# Types where an event can name a website of its own, which comes first, then its page: (.., the own website, the page)
OWN_FIRST = {
    "localist": [("a website", localist(1, "Fair", "2026-12-10T19:00:00-05:00", url=OWN), OWN, "https://cal.example/event/x"),
                 ("no website", localist(1, "Fair", "2026-12-10T19:00:00-05:00"), None, "https://cal.example/event/x"),
                 ("no website, no page", localist(1, "Fair", "2026-12-10T19:00:00-05:00", localist_url=None),
                  None, None)],
    "nps_events": [("a website", event(infourl=OWN), OWN, NPS + event()["id"]),
                   ("no website", event(), None, NPS + event()["id"])],
    "revize_calendar": [("a website", revize(1, "Fair", "2026-12-10T19:00:00", url=OWN), OWN, OWN),
                        ("no website", revize(1, "Fair", "2026-12-10T19:00:00"), None, None),
                        ("a website, weekly", revize(1, "Fair", "2026-12-10T19:00:00", url=OWN, rrule=WEEKLY), OWN, OWN)],
}
OWN_FIRST_PAGES = {
    "localist": lambda ev: [("/events?", {"events": [ev], "page": {"total": 1}})],
    "nps_events": lambda ev: [("/events?", answer(ev))],
    "revize_calendar": lambda ev: [("calendar_data_handler", [ev])],
}
CAL = {"name": "c", "timezone": "America/New_York"}


def links(*occs):
    """(the link, the line "Website:", the links under "Source:") of the one entry, or of entries that are alike."""
    got = set()
    for g in es.group_occs(list(occs), {}, 0.6)[0]:
        e = es.build_entry(g, CAL, {})
        line = re.search(r"(?m)^Website: (.*)$", e.description)
        got.add((e.url, line and line[1], *re.findall(r"(?m)^- [^:\n]*: ?(.*)$", e.description)))
    one, = got
    return one


class TestLinks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = {typ: dict(keys, type=typ) for typ, (keys, _pages) in sources().items()}
        cls.keys["json_feed"] = dict(cls.keys["json_feed"], items="", fields={"id": "id", "title": "t", "start": "s", "url": "u"})
        cls.keys["recdesk"]["event_types"] = ["P", "R"]

    def entry(self, typ, pages, **more):
        """The links of the entry of this source with these keys more."""
        occs, ctx, _calls = fetch({**self.keys[typ], **more}, pages)
        self.assertEqual(ctx.parse_errors, 0, ctx.logs)
        return links(*occs)

    def test_every_type_with_website_is_here(self):
        have = {typ for typ, keys in es.SOURCE_KEYS.items() if "website" in keys}
        self.assertEqual(have, set(PAGE_FIRST) | set(NO_PAGE) | set(OWN_FIRST))
        self.assertEqual(len(have), len(PAGE_FIRST) + len(NO_PAGE) + len(OWN_FIRST))

    def test_the_page_of_an_event_goes_before_website(self):
        for typ, cases in PAGE_FIRST.items():
            self.assertTrue(cases[0][2] and (typ, cases[0][0]) not in NOT_ITS_OWN, typ)  # each type has such an event
            for what, pages, own in cases:
                with self.subTest(typ, gives=what):
                    self.assertEqual(self.entry(typ, pages), (own or "", None, own or ""))
                    page = own if (typ, what) not in NOT_ITS_OWN else None
                    self.assertEqual(self.entry(typ, pages, website=WEB), (page or WEB, WEB, own or WEB))

    def test_website_is_the_link_of_every_entry_of_a_type_without_pages(self):
        for typ, cases in NO_PAGE.items():
            for what, pages, own in cases:
                with self.subTest(typ, gives=what):
                    self.assertEqual(self.entry(typ, pages), (own or "", None, own or ""))
                    self.assertEqual(self.entry(typ, pages, website=WEB), (WEB, WEB, own or WEB))

    def test_the_own_website_of_an_event_comes_first(self):
        for typ, cases in OWN_FIRST.items():
            for what, ev, own, page in cases:
                with self.subTest(typ, gives=what):
                    pages = OWN_FIRST_PAGES[typ](ev)
                    # without a page: revize_calendar has the front page of the town under "Source:"
                    without = page or ("https://town.example/" if typ == "revize_calendar" else "")
                    self.assertEqual(self.entry(typ, pages), (own or without, own, without))
                    self.assertEqual(self.entry(typ, pages, website=WEB), (own or page or WEB, own or WEB, page or WEB))

    def test_a_repeating_event_of_revize_without_a_website_gets_no_line(self):
        pages = OWN_FIRST_PAGES["revize_calendar"](revize(1, "Fair", "2026-12-10T19:00:00", rrule=WEEKLY))
        self.assertEqual(self.entry("revize_calendar", pages, website=WEB), (WEB, None, WEB))

    def test_site_url_is_for_events_without_a_link(self):
        self.assertEqual({typ for typ, keys in es.SOURCE_KEYS.items() if "site_url" in keys}, {"ics_feed", "json_feed", "rss_feed"})
        for typ in ("json_feed", "rss_feed"):
            for what, pages, own in PAGE_FIRST[typ]:
                with self.subTest(typ, gives=what):
                    self.assertEqual(self.entry(typ, pages, site_url=SITE), (own or SITE, None, own or SITE))
                    self.assertEqual(self.entry(typ, pages, site_url=SITE, website=WEB),
                                     (own or SITE, WEB, own or SITE))
        for own in (OWN, None):                              # the URL of a VEVENT is its website too
            page = feed(vevent("a", "Fair", "20261210T190000", extra=["URL:" + own] if own else []))
            with self.subTest("ics_feed", own=own):
                self.assertEqual(self.entry("ics_feed", [("schedule", page)], site_url=SITE), (own or SITE, own, own or SITE))

    def test_a_merged_entry(self):
        def one(typ, case, prio, **more):
            """The event of one source with this priority."""
            o, = fetch(dict(self.keys[typ], id="p%d" % prio, **more), case[1])[0]
            o.priority = prio
            return o

        page, none = PAGE_FIRST["json_feed"]
        ics = {own: ("", [("schedule", feed(vevent("a", "Fair", "20261210", extra=["URL:" + own] if own else [])))])
               for own in (SITE, None)}
        # website is the link only when no source has one for its event, whichever source has the key
        self.assertEqual(links(one("json_feed", page, 5), one("json_feed", none, 1, website=WEB)), (OWN, WEB, OWN, WEB))
        self.assertEqual(links(one("json_feed", none, 5, website=WEB), one("json_feed", page, 1)), (OWN, WEB, WEB, OWN))
        self.assertEqual(links(one("json_feed", none, 5, website=WEB), one("json_feed", none, 1, website=SITE)),
                         (WEB, WEB, WEB, SITE))
        # the page of an event in localist is its link too
        fair = ("", OWN_FIRST_PAGES["localist"](OWN_FIRST["localist"][1][1]))
        self.assertEqual(links(one("json_feed", none, 5, website=WEB), one("localist", fair, 1, website=SITE)),
                         ("https://cal.example/event/x", WEB, WEB, "https://cal.example/event/x"))
        # of two links the source with the higher priority gives it
        self.assertEqual(links(one("json_feed", page, 5, website=WEB), one("ics_feed", ics[SITE], 1)),
                         (OWN, WEB, OWN, SITE))
        self.assertEqual(links(one("ics_feed", ics[SITE], 5), one("json_feed", page, 1, website=WEB)),
                         (SITE, SITE, SITE, OWN))
        self.assertEqual(links(one("json_feed", page, 5), one("ics_feed", ics[SITE], 3),
                               one("json_feed", none, 1, website=WEB)),
                         (SITE, SITE, OWN, SITE, WEB))
        # the address of a feed is not the link of an event
        feed_url = self.keys["ics_feed"]["feed_url"]
        self.assertEqual(links(one("ics_feed", ics[None], 5), one("json_feed", none, 1, website=WEB)),
                         (WEB, WEB, feed_url, WEB))
        # without the key nothing is new: a website that an event names goes before the page of another source
        self.assertEqual(links(one("json_feed", page, 5), one("ics_feed", ics[SITE], 1)), (SITE, SITE, OWN, SITE))

    def test_the_front_page_of_a_revize_site_is_not_the_link_of_an_event(self):
        for rule in ({}, {"rrule": "DTSTART:20261210T190000\nRRULE:FREQ=WEEKLY;COUNT=1"}):
            low, = fetch(self.keys["revize_calendar"],
                         OWN_FIRST_PAGES["revize_calendar"](revize(1, "Fair", "2026-12-10T19:00:00", **rule)))[0]
            high, = fetch(dict(self.keys["json_feed"], id="high", website=WEB), PAGE_FIRST["json_feed"][1][1])[0]
            high.priority = 5
            self.assertEqual(links(high, low), (WEB, WEB, WEB, "https://town.example/"))

    def test_the_documentation_lists_them_at_every_type(self):
        part = read("docs/configuration.md").split("\n## `[[calendar.source]]`\n")[1].split("\n## ")[0]
        rows = [x.split(" | ", 1) for x in part.splitlines() if x.startswith("| `")]
        for typ, keys in es.SOURCE_KEYS.items():
            row, = [text for names, text in rows if "`%s`" % typ in names]
            for key in ("website", "site_url"):
                self.assertEqual("`%s` (" % key in row, key in keys, (typ, key))
            if "website" in keys:
                said = re.search(r"`website` \(([^)]*)\)", row)[1]
                self.assertEqual(said.startswith("link for events without a page of their own"),
                                 typ not in ("oparl", "apptegy", "revize_calendar"), typ)
                self.assertEqual("of every entry" in said and ("`" not in said or "`%s`" % typ in said),
                                 typ in NO_PAGE, typ)

    def test_keys_without_an_effect_are_no_keys_of_the_type(self):
        for typ in NO_DESCRIPTION:
            _what, pages, _own = {**PAGE_FIRST, **NO_PAGE}[typ][0]
            with self.subTest(typ):
                with_it, without = ([dataclasses.asdict(o) for o in occs] for occs, _ctx, _calls in (
                    fetch({**self.keys[typ], "use_description": on}, pages) for on in (True, False)))
                self.assertTrue(with_it)
                self.assertEqual(with_it, without)
                src = {**self.keys[typ], "id": "s", "use_description": False}
                text, = es.unknown_keys({"global": {}, "calendar": [{"name": "c", "source": [src]}]})
                self.assertEqual(text, "key=use_description table=[[calendar.source]] calendar=c source=s "
                                       "(it does nothing: a source of type %s does not have it)" % typ)

    def test_keep_uids_is_no_key_of_revize(self):
        """With and without it the entries are the same, and the same as before the key was taken out."""
        events = [revize(1, "Fair", "2026-12-10T19:00:00"), revize(2, "Market", "2026-12-10T19:00:00", rrule=WEEKLY),
                  revize(7, "Walk", "2026-12-10T19:00:00", rrule="DTSTART:20261210T190000")]
        src = {**self.keys["revize_calendar"], "id": "s"}
        with_it, without = ([dataclasses.asdict(o) for o in fetch(s, [("calendar_data_handler", events)])[0]]
                            for s in ({**src, "keep_uids": True}, src))
        self.assertEqual(with_it, without)
        self.assertEqual([(o["key"], o["feed_uid"]) for o in without],
                         [("s:1", ""), ("s:2/20261210", ""), ("s:2/20261217", ""), ("s:7", "")])
        text, = es.unknown_keys({"global": {}, "calendar": [{"name": "c", "source": [{**src, "keep_uids": True}]}]})
        self.assertIn("key=keep_uids ", text)
        self.assertIn("(it does nothing: a source of type revize_calendar does not have it, and "
                      "entries in the calendar keep their UIDs)", text)


class TestTheChangeOfTheLinks(Case):
    def test_an_entry_from_before_is_written_once(self):
        """Until 0.8.0 website was the link of the event with a page too: that entry changes once, the other never."""
        web = 'website = "%s"' % WEB
        with mock.patch.object(es, "entry_link", lambda occs: occs[0].website_line):
            self.assertIn("2 events added", self.main("run", extra=web)[1])
        self.assertEqual(self.calendar().count("URL;VALUE=URI:%s" % WEB), 2)
        self.assertIn("0 events added, 1 changed, 1 as before", self.main("run", extra=web)[1])
        self.assertEqual(self.calendar().count("URL;VALUE=URI:%s" % WEB), 1)
        self.assertIn("URL;VALUE=URI:https://data.example.org/1", self.calendar())
        self.assertNotIn("UPDATE", self.main("run", "--dry-run", extra=web)[1])
        self.assertIn("0 events added, 0 changed, 2 as before", self.main("run", extra=web)[1])


if __name__ == "__main__":
    unittest.main()
