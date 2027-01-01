"""The filters on time, ages and price, and what they do to entries that are in the calendar already."""
import datetime as dt
import json
import os
import re
import shutil
import unittest

import test_faults as faults
from test_meetings import load_source
from test_towncal import Env, cp_li, cp_page, es

FEED = "https://data.example.org/events.json"
FIELDS = {"id": "id", "title": "t", "start": "s", "cost": "c", "ages": "a", "venue": "v"}


def rows(*items):
    return json.dumps([dict(zip("itsca", (n,) + it), id=n, v="Hall") for n, it in enumerate(items, 1)])


def env(body, mirror=False, filters=None, **source):
    e = Env({FEED: body}, filters=filters or {}, mirror_delete=mirror, source=[
        dict({"id": "d", "name": "Data", "type": "json_feed", "feed_url": FEED, "fields": FIELDS}, **source)])
    return e


def titles(e):
    return sorted(t for _s, t in e.dav.summaries())


# 2026-12-11 is a Friday
WEEK = rows(("Fri noon", "2026-12-11T12:00", "", ""), ("Fri evening", "2026-12-11T17:00", "", ""), ("Fri night", "2026-12-11T21:00", "", ""),
            ("Sat morning", "2026-12-12T09:00", "", ""), ("Sun", "2026-12-13", "", ""), ("Mon", "2026-12-14", "", ""))


class TestTimes(unittest.TestCase):
    def test_rules(self):
        for text, want in (("sat", ({5}, 0, 1440)), ("Sat-Sun", ({5, 6}, 0, 1440)), ("fri-mon", ({4, 5, 6, 0}, 0, 1440)),
                           (" mon-fri 17:00-24:00 ", ({0, 1, 2, 3, 4}, 1020, 1440)), ("wed 9:30-12:00", ({2}, 570, 720))):
            self.assertEqual(es.times_rule(text), want)
        for bad in ("", "weekend", "sat 17:00", "mon-fri 22:00-02:00", "mon 17:00-17:00", "mon 17:00-24:01", "mon 17:60-19:00",
                    "monday", "17:00-19:00", 5, None):
            with self.assertRaisesRegex(ValueError, "is not a time like"):
                es.times_rule(bad)

    def test_weekend_and_after_work(self):
        e = env(WEEK, filters={"only_times": ["sat-sun", "mon-fri 17:00-21:00"]})
        self.assertEqual(e.run()[0], 0)
        # 17:00 is in, 21:00 is not; without a time the day decides
        self.assertEqual(titles(e), ["Fri evening", "Mon", "Sat morning", "Sun"])

    def test_both_levels_must_match(self):
        e = env(WEEK, filters={"only_times": ["fri-sat"]}, only_times=["sat-sun"])
        e.run()
        self.assertEqual(titles(e), ["Sat morning"])

    def test_the_time_is_the_calendars(self):
        """02:00 UTC on Saturday is Friday evening in New York."""
        e = env(rows(("Late", "2026-12-12T02:00:00Z", "", "")), only_times=["fri 21:00-22:00"])
        e.run()
        self.assertEqual(titles(e), ["Late"])


class TestPriceAndAges(unittest.TestCase):
    def test_price_kind(self):
        for kind, texts in {
            "free": ("Free", "FREE admission", "Free for all", "free for everyone", "$0", "0", "0.00", "No charge", "$0.00", "0,00 \u20ac", "Free, ages 5+"),
            "paid": ("$10", "10", "5 - 12", "$5.50 - $12", "12 EUR", "\u20ac 8", "20 dollars", "1,200.00", "1.000 \u20ac", "10.000 EUR", "1.000,00 \u20ac", "$15-20", "5,- \u20ac", "5,-- EUR", "$ 0.50"),
            None: ("", None, "See website", "Free for members, $10 for others", "$0 - $20", "Suggested donation $5", "Free with admission",
                   "free for kids under 5", "Not free", "Gluten-free", "Ages 5 and up", "Free parking", "$10, free parking", "Room 12"),
        }.items():
            for text in texts:
                self.assertEqual(es.price_kind(text), kind, text)

    PRICES = rows(("Free one", "2026-12-12", "Free", ""), ("Dear one", "2026-12-12", "$12", ""), ("Silent one", "2026-12-12", "", ""))

    def test_only_free_and_exclude_paid(self):
        for keys, want in (({}, ["Dear one", "Free one", "Silent one"]), ({"only_free": True}, ["Free one"]),
                           ({"exclude_paid": True}, ["Free one", "Silent one"]), ({"only_free": False}, ["Dear one", "Free one", "Silent one"])):
            for level in ("source", "calendar"):
                e = env(self.PRICES, filters=keys) if level == "calendar" else env(self.PRICES, **keys)
                e.run()
                self.assertEqual(titles(e), want, (keys, level))

    def test_ages(self):
        body = rows(("Story time", "2026-12-12", "", "Children, Families"), ("Tax help", "2026-12-12", "", "Adults"), ("Fair", "2026-12-12", "", ""))
        for keys, want in (({"only_age": ["(?i)child"]}, ["Story time"]), ({"exclude_age": ["(?i)adult"]}, ["Fair", "Story time"])):
            e = env(body, **keys)
            e.run()
            self.assertEqual(titles(e), want)
        self.assertIn("Ages: Adults.", env_text(body, "Tax help"))

    def page(self, **more):
        ev = {"@type": "Event", "name": "Show", "startDate": "2026-12-12T19:00:00-05:00", **more}
        ctx = es.Ctx(None, es.ZoneInfo("America/New_York"), dt.date(2026, 12, 8), dt.date(2027, 12, 8), lambda *a: True)
        return es._jsonld_event({"id": "s"}, ctx, "https://x.example.org/show", ev)[0]

    def test_json_ld(self):
        """Prices and ages are known to the filters and change no word of the entry."""
        for more, kind in (({"offers": {"price": 0}}, "free"), ({"offers": {"price": "15"}}, "paid"), ({"isAccessibleForFree": True}, "free"),
                           ({"offers": [{"price": "0"}, {"price": 20}]}, None), ({"offers": [{"lowPrice": 5, "highPrice": 9}]}, "paid"),
                           ({"offers": None}, None), ({"offers": ["x", {"price": None}, {"price": {}}]}, None), ({}, None)):
            o = self.page(**more)
            self.assertEqual((es.price_kind(o.price), o.cost, o.notes), (kind, "", self.page().notes), more)
        self.assertEqual(self.page(typicalAgeRange="6-12").ages, "6-12")
        self.assertEqual(self.page(typicalAgeRange=json.loads("[" * 600 + "]" * 600)).ages, "")


def env_text(body, title):
    e = env(body)
    e.run()
    return re.sub(r"\r\n[ \t]", "", next(t for _h, (_e, t) in e.dav.items.items() if title in t))


class TestEntriesThatAreThere(unittest.TestCase):
    BEFORE = rows(("Concert", "2026-12-11T19:00", "", ""))
    AFTER = rows(("Concert", "2026-12-11T14:00", "", ""), ("Lunch", "2026-12-11T12:00", "", ""))

    def moved(self, mirror):
        e = env(self.BEFORE, mirror=mirror, only_times=["mon-fri 17:00-24:00"])
        e.run()
        e.run()
        self.assertEqual(titles(e), ["Concert"])
        e.web.pages[FEED] = self.AFTER
        return e, e.run(advance_h=30)

    def test_a_new_time_outside_the_filter_reaches_the_entry(self):
        """Nothing deletes the entry, so it must not go on showing the old time."""
        e, (rc, c) = self.moved(False)
        self.assertEqual((rc, c["updated"], c["added"], c["deleted"]), (0, 1, 0, 0), e.lines)
        self.assertEqual(e.dav.summaries(), [("20261211T140000", "Concert")])

    def test_a_mirror_calendar_deletes_it(self):
        e, (rc, c) = self.moved(True)
        self.assertEqual((rc, c["deleted"], c["added"], e.dav.items), (0, 1, 0, {}), e.lines)

    def test_a_past_entry_lets_nothing_in(self):
        """Next year's edition on the same page is a new event, so the filters count for it."""
        e = env(rows(("Fair", "2026-12-12T19:00", "", "")))
        e.run()
        e.today = dt.date(2026, 12, 20)
        e.cfg["calendar"][0]["source"][0]["only_times"] = ["mon-fri 17:00-24:00"]
        e.web.pages[FEED] = rows(("Fair", "2027-06-12T12:00", "", ""))
        _rc, c = e.run(advance_h=300)
        self.assertEqual((c["added"], e.dav.summaries()), (0, [("20261212T190000", "Fair")]), e.lines)

    def test_from_one_day_to_two(self):
        e = env(rows(("Fair", "2026-12-12", "", "")), fields=dict(FIELDS, end="e"), only_times=["sat"])
        e.run()
        e.web.pages[FEED] = json.dumps([{"id": 1, "t": "Fair", "s": "2026-12-13", "e": "2026-12-14", "v": "Hall"}])
        e.run(advance_h=30)
        self.assertEqual(e.dav.summaries(), [("20261213", "Fair")], e.lines)

    def test_a_page_that_fails_takes_no_event_out_of_a_mirror_calendar(self):
        """Its page names the place; the list says that the event is on."""
        detail = ('<div itemprop="description">D</div><ul itemprop="documents"></ul><div><span itemprop="address">'
                  '<span itemprop="streetAddress">Bandstand<br>1 Main St</span></span></div>')
        for fault, cached in ((404, True), (503, False)):
            e = faults.world("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0,
                                                    "detail_max_age_hours": 1, "only_venue": ["Bandstand"]},
                             [("EID=1", detail), ("EID=2", ""), ("month=12", cp_page({25: [cp_li(1, "Concert", "December 12, 2026, 3:00 PM - 8:00 PM")]}))])
            self.assertEqual(len(e.dav.items), 1)
            if not cached:
                shutil.rmtree(os.path.join(e.tmp.name, "cache"))
            e.web.faults["EID=1"] = fault
            e.web.faults["EID=2"] = 503
            e.web.pages[-1][1] = cp_page({25: [cp_li(n, t, "December 12, 2026, 3:00 PM - 8:00 PM") for n, t in ((1, "Concert"), (2, "Lecture"))]})
            _rc, c = faults.run(e, advance_h=30)
            self.assertEqual((c["deleted"], c["added"], len(e.dav.items)), (0, 0, 1), e.lines)       # a new one without a place stays out

    def civicplus(self, *rows):
        """A mirror calendar for one place and its run: rows = (id, title, date) of the list."""
        e = faults.world("civicplus_calendar", {"base_url": "https://town.example", "categories": {"25": "Events"}, "months_ahead": 0,
                                                "detail_max_age_hours": 1, "only_venue": ["Bandstand"]},
                         [("EID=1", self.PLACE % "Bandstand"), ("EID=2", self.PLACE % "Bandstand"), ("month=12", self.listed(*rows))])
        self.assertEqual(len(e.dav.items), len(rows), e.lines)
        return e

    PLACE = ('<div itemprop="description">D</div><ul itemprop="documents"></ul><div><span itemprop="address">'
             '<span itemprop="streetAddress">%s<br>1 Main St</span></span></div>')

    @staticmethod
    def listed(*rows):
        return cp_page({25: [cp_li(n, t, "December %d, 2026, 3:00 PM - 8:00 PM" % d) for n, t, d in rows]})

    def next_run(self, e, *rows, page=503):
        """The next run with a new list; page: the answer for the page of event 1, of which there is no copy."""
        shutil.rmtree(os.path.join(e.tmp.name, "cache"))
        e.web.faults.clear()
        if page:
            e.web.faults["EID=1"] = page
        e.web.pages[-1][1] = self.listed(*rows)
        return faults.run(e, advance_h=30)[1]

    def test_a_new_key_and_a_page_that_fails_at_once(self):
        """One date becomes two, two become one, a date moves: the key of the event changes. Its page names the
        place, so while that cannot be read nothing says that the event left the place."""
        one, two, moved = ((1, "Concert", 12),), ((1, "Concert", 12), (1, "Concert", 19)), ((1, "Concert", 12), (1, "Concert", 20))
        for before, after in ((one, two), (two, one), (two, moved)):
            for page in (503, 404):
                with self.subTest(before=before, after=after, page=page):
                    e = self.civicplus(*before)
                    c = self.next_run(e, *after, page=page)
                    self.assertEqual((c["deleted"], len(e.dav.items)), (0, len(before)), e.lines)
                    c = self.next_run(e, *after, page=None)       # the page is back: the calendar shows the list
                    self.assertEqual([x for x, _t in e.dav.summaries()], ["202612%dT150000" % d for _n, _t, d in after], e.lines)

    def test_a_page_that_fails_holds_only_its_own_event(self):
        e = self.civicplus((1, "Concert", 12), (2, "Lecture", 13))
        c = self.next_run(e, (1, "Concert", 12), (1, "Concert", 19))
        self.assertEqual((c["deleted"], titles(e)), (1, ["Concert"]), e.lines)

    def test_a_page_that_fails_does_not_hold_what_another_filter_takes_out(self):
        e = self.civicplus((1, "Concert", 12))
        e.cfg["calendar"][0]["source"][0]["only_times"] = ["mon-fri"]
        c = self.next_run(e, (1, "Concert", 12), (1, "Concert", 19))
        self.assertEqual((c["deleted"], e.dav.items), (1, {}), e.lines)

    def test_a_page_that_names_another_place_deletes(self):
        e = self.civicplus((1, "Concert", 12))
        e.web.pages[0] = ["EID=1", self.PLACE % "Library"]
        c = self.next_run(e, (1, "Concert", 12), (1, "Concert", 19), page=None)
        self.assertEqual((c["deleted"], e.dav.items), (1, {}), e.lines)

    def test_a_filter_that_is_new_deletes_nothing(self):
        e = env(self.AFTER)
        e.run()
        self.assertEqual(e.run()[1]["unchanged"], 2)
        e.cfg["calendar"][0]["source"][0]["only_times"] = ["sat-sun"]
        rc, c = e.run()
        self.assertEqual((rc, c["unchanged"], c["deleted"], c["updated"]), (0, 2, 0, 0), e.lines)


class TestConfig(unittest.TestCase):
    def test_checks(self):
        ok = {"type": "legistar", "client": "x"}
        load_source(dict(ok, only_times=["sat"], only_age=["a"], exclude_age=["b"], only_free=True, exclude_paid=False))
        for keys, msg in (({"only_times": "sat"}, "only_times must be a list"), ({"only_times": ["weekend"]}, "only_times: 'weekend' is not a time"),
                          ({"only_free": "yes"}, "only_free must be true or false"), ({"exclude_paid": 1}, "exclude_paid must be"),
                          ({"only_age": "x"}, "only_age must be a list"), ({"exclude_age": ["("]}, "bad regex")):
            with self.assertRaisesRegex(ValueError, msg):
                load_source(dict(ok, **keys))
            with self.assertRaisesRegex(ValueError, "filters: "):
                load_source(ok, filters=keys)


if __name__ == "__main__":
    unittest.main()
