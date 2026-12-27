"""Tests for the ics_feed source type and the takeover of an older importer's items
(keep_uids, adopt_feed_uids). Same fakes as test_towncal (fake web, in-memory CalDAV behind the
real client).

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import os
import re
import tempfile
import unittest
from zoneinfo import ZoneInfo

from test_towncal import COLL, TZ, Env, Web, es

FEED = "https://feeds.example.org/team/schedule.ics"


def unfold(t):
    return re.sub(r"\r\n[ \t]", "", t)


def vevent(uid, summary, start, end=None, extra=()):
    lines = ["BEGIN:VEVENT", "UID:" + uid, "DTSTAMP:20261201T000000Z", "SUMMARY:" + summary]
    lines.append(start if start.startswith("DTSTART") else "DTSTART:" + start)
    if end:
        lines.append(end if end.startswith(("DTEND", "DURATION")) else "DTEND:" + end)
    lines += list(extra)
    lines.append("END:VEVENT")
    return "\r\n".join(lines)


def feed(*events):
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Example//Feed//EN", "METHOD:PUBLISH"]
                       + list(events) + ["END:VCALENDAR"]) + "\r\n"


ALARM = ["BEGIN:VALARM", "TRIGGER:-PT15M", "ACTION:DISPLAY", "DESCRIPTION:Reminder", "END:VALARM"]


def game(uid, summary, start, end, alarm=True):
    return vevent(uid, summary, start, end, ["LOCATION:Example Arena",
                                             "DESCRIPTION:Tickets\\nhttps://tickets.example.org/x"]
                  + (ALARM if alarm else []))


def source(**over):
    s = {"id": "team", "name": "Example team schedule", "type": "ics_feed", "priority": 10, "feed_url": FEED}
    s.update(over)
    return [s]


def env(body, **cal_over):
    cal_over.setdefault("source", source())
    cal_over.setdefault("filters", {"exclude_title": [r"(?i)\bmeeting\b"]})
    return Env({FEED: body}, **cal_over)


def old_item(uid, summary, start, end):
    """An item as the old importer wrote it: the feed's VEVENT verbatim, file <uid>.ics."""
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//old-importer//EN\r\n" +
            game(uid, summary, start, end) + "\r\nEND:VCALENDAR\r\n")


class TestTimesAreLocal(unittest.TestCase):
    """A site whose software is set to UTC+0 writes its clock times with a Z (or TZID=UTC)."""

    def starts(self, body, today=dt.date(2026, 10, 20), **over):
        e = env(body, source=source(**over))
        e.today = today
        self.assertEqual(e.run()[1]["parse_errors"], 0)
        return sorted(re.search(r"\nDTSTART([^\r]*)", x)[1] + " " + re.search(r"\nDTEND([^\r]*)", x)[1]
                      for x in (text.split("BEGIN:VEVENT")[1] for _tag, text in e.dav.items.values()))

    def test_the_clock_time_counts_in_summer_and_winter(self):
        body = feed(vevent("a@example.org", "Fair", "20261024T180000Z", "20261024T200000Z"),
                    vevent("b@example.org", "Market", "DTSTART;TZID=UTC:20261107T090000", "DTEND;TZID=UTC:20261107T120000"),
                    vevent("c@example.org", "Holiday", "DTSTART;VALUE=DATE:20261111", "DTEND;VALUE=DATE:20261112"))
        ny = ";TZID=America/New_York:"
        day = ";VALUE=DATE:20261111 ;VALUE=DATE:20261112"
        self.assertEqual(self.starts(body, times_are_local=True), [
            ny + "20261024T180000 " + ny + "20261024T200000", ny + "20261107T090000 " + ny + "20261107T120000", day])
        for off in ({}, {"times_are_local": False}):         # off: the feed's word counts
            self.assertEqual(self.starts(body, **off), [
                ny + "20261024T140000 " + ny + "20261024T160000", ny + "20261107T040000 " + ny + "20261107T070000", day])

    def test_a_series_with_its_exceptions_over_the_clock_change(self):
        # weekly at 21:00 from 21 October: 28 October left out, 4 November moved to 19:30, last one 18 November
        body = feed(vevent("s@example.org", "Open Stage", "20261021T210000Z", "20261021T220000Z",
                           ["RRULE:FREQ=WEEKLY;UNTIL=20261118T210000Z", "EXDATE:20261028T210000Z", "RDATE:20261120T210000Z"]),
                    vevent("s@example.org", "Open Stage", "20261104T193000Z", "20261104T203000Z",
                           ["RECURRENCE-ID:20261104T210000Z"]))
        got = [x.split(" ")[0].split(":")[1] for x in self.starts(body, times_are_local=True)]
        self.assertEqual(got, ["20261021T210000", "20261104T193000", "20261111T210000", "20261118T210000", "20261120T210000"])

    def test_it_must_be_true_or_false(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml") as f:
            f.write('[global]\ncaldav_url = "http://127.0.0.1:5232"\ncaldav_user = "u"\n[[calendar]]\nname = "a"\n'
                    'display_name = "A"\ntimezone = "UTC"\ncollection = "/u/a/"\n[[calendar.source]]\nid = "x"\n'
                    'type = "ics_feed"\nfeed_url = "%s"\ntimes_are_local = "false"\n' % FEED)
            f.flush()
            with self.assertRaisesRegex(ValueError, "times_are_local must be true or false"):
                es.load_config(f.name)


class TestShapes(unittest.TestCase):
    """Feeds as two platforms write them (made-up events)."""

    def occs(self, tz, *events):
        """The entries of a feed for the 40 days from 1 December 2026."""
        with tempfile.TemporaryDirectory() as cache:
            fetcher = es.Fetcher(cache, "test/1", sleep=lambda s: None, transport=lambda u, h, t, data=None:
                                 (404, {}, b"") if u.endswith("/robots.txt") else (200, {}, feed(*events).encode()))
            ctx = es.Ctx(fetcher, ZoneInfo(tz), dt.date(2026, 12, 1), dt.date(2027, 1, 10),
                         lambda title, category="": True, log=lambda level, msg: None)
            return [(o.title, o.day, o.start, o.end) for o in es.fetch_ics_feed(source()[0], ctx)]

    def test_municode_meetings_end_is_the_start(self):
        got = self.occs("America/New_York", "BEGIN:VEVENT\r\nUID:calendar.1.field_calendar_date.0@exampleton-ex.municodemeetings\r\n .com\r\n"
                        "DTSTART;TZID=America/Chicago:20261208T180000\r\nDTEND;TZID=America/Chicago:20261208T180000\r\n"
                        "SUMMARY:City Council\r\nURL;TYPE=URI:https://exampleton-ex.municodemeetings.com/bc/pa\r\n ge/1\r\nEND:VEVENT")
        self.assertEqual([(t, d) for t, d, _s, _e in got], [("City Council", dt.date(2026, 12, 8))])
        start = got[0][2]
        self.assertEqual(start.astimezone(ZoneInfo("America/Chicago")).hour, 18)

    def test_events_manager_days_without_hours(self):
        # days entered without hours: midnight of the first to midnight of the last day, which belongs to the event
        got = self.occs("Europe/Copenhagen", "BEGIN:VEVENT\r\nUID:7@club.example\r\nDTSTART;TZID=Europe/Copenhagen:20261205T000000\r\n"
                        "DTEND;TZID=Europe/Copenhagen:20261207T000000\r\nSUMMARY:Quilt show\r\nEND:VEVENT")
        self.assertEqual([(d, s, e) for _t, d, s, e in got],
                         [(dt.date(2026, 12, d), None, None) for d in (5, 6, 7)])


class TestParse(unittest.TestCase):
    def test_components_unfold_and_skip_others(self):
        text = feed("BEGIN:VTIMEZONE\r\nTZID:X\r\nBEGIN:STANDARD\r\nDTSTART:19700101T000000\r\nEND:STANDARD\r\n"
                    "END:VTIMEZONE", vevent("a1", "Long\r\n  title", "20261210T190000Z", extra=ALARM),
                    "BEGIN:VTODO\r\nUID:t\r\nSUMMARY:todo\r\nEND:VTODO")
        evs, _whole = es.ics_components(text)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["SUMMARY"][0][1], "Long title")
        self.assertEqual(evs[0]["_alarms"][0]["TRIGGER"][1], "-PT15M")
        self.assertNotIn("DESCRIPTION", evs[0])          # the alarm's DESCRIPTION is not the event's

    def test_not_a_calendar(self):
        with self.assertRaises(es.SourceError):
            es.ics_components("<html>503</html>")

    def test_values(self):
        self.assertEqual(es.ics_unescape(r"a\, b\; c\\d\ne"), "a, b; c\\d\ne")
        d, ad = es.ics_value_dt({"VALUE": "DATE"}, "20261224", TZ)
        self.assertEqual((d, ad), (dt.date(2026, 12, 24), True))
        t, _ = es.ics_value_dt({"TZID": "/example.org/2005/America/Chicago"}, "20261210T190000", TZ)
        self.assertEqual(t.astimezone(TZ).hour, 20)
        t, _ = es.ics_value_dt({"TZID": "Eastern Standard Time"}, "20261210T190000", TZ)
        self.assertEqual(t.utcoffset(), dt.timedelta(hours=-5))
        t, _ = es.ics_value_dt({}, "20261210T190000", TZ)           # floating: the calendar's zone
        self.assertEqual(t.tzinfo, TZ)
        with self.assertRaises(ValueError):
            es.ics_value_dt({"TZID": "Mars/Olympus"}, "20261210T190000", TZ)
        self.assertEqual(es.ics_duration("PT1H30M"), dt.timedelta(minutes=90))
        with self.assertRaises(ValueError):
            es.ics_duration("-PT1H")


class TestRrule(unittest.TestCase):
    def days(self, rule, start, lo=dt.date(2026, 1, 1), hi=dt.date(2027, 12, 31)):
        return es.rrule_dates(rule, start, lo, hi)

    def test_weekly_byday_count(self):
        d = self.days("FREQ=WEEKLY;BYDAY=TU,TH;COUNT=4", dt.date(2026, 12, 1))
        self.assertEqual(d, [dt.date(2026, 12, 1), dt.date(2026, 12, 3), dt.date(2026, 12, 8), dt.date(2026, 12, 10)])

    def test_count_counts_days_before_the_window(self):
        d = self.days("FREQ=DAILY;COUNT=5", dt.date(2026, 12, 1), lo=dt.date(2026, 12, 4))
        self.assertEqual(d, [dt.date(2026, 12, 4), dt.date(2026, 12, 5)])

    def test_monthly_ordinal_and_monthday(self):
        self.assertEqual(self.days("FREQ=MONTHLY;BYDAY=2TU;COUNT=3", dt.date(2026, 12, 8)),
                         [dt.date(2026, 12, 8), dt.date(2027, 1, 12), dt.date(2027, 2, 9)])
        self.assertEqual(self.days("FREQ=MONTHLY;BYDAY=-1FR;COUNT=2", dt.date(2026, 12, 25)),
                         [dt.date(2026, 12, 25), dt.date(2027, 1, 29)])
        self.assertEqual(self.days("FREQ=MONTHLY;COUNT=3", dt.date(2027, 1, 31)),       # no Feb 31
                         [dt.date(2027, 1, 31), dt.date(2027, 3, 31), dt.date(2027, 5, 31)])
        self.assertEqual(self.days("FREQ=MONTHLY;BYMONTHDAY=-1;COUNT=2", dt.date(2027, 1, 31)),
                         [dt.date(2027, 1, 31), dt.date(2027, 2, 28)])

    def test_byday_narrows_daily_and_bymonthday(self):
        self.assertEqual(self.days("FREQ=DAILY;BYDAY=MO,WE,FR;COUNT=4", dt.date(2027, 1, 4)),
                         [dt.date(2027, 1, 4), dt.date(2027, 1, 6), dt.date(2027, 1, 8), dt.date(2027, 1, 11)])
        self.assertEqual(self.days("FREQ=MONTHLY;BYDAY=FR;BYMONTHDAY=13;COUNT=2", dt.date(2026, 11, 13)),
                         [dt.date(2026, 11, 13), dt.date(2027, 8, 13)])
        self.assertEqual(self.days("FREQ=DAILY;INTERVAL=7;BYDAY=TU", dt.date(2027, 1, 4), hi=dt.date(2027, 3, 1)), [])
        with self.assertRaises(ValueError):
            self.days("FREQ=DAILY;BYDAY=2TU", dt.date(2027, 1, 4))

    def test_bysetpos(self):
        self.assertEqual(self.days("FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1;COUNT=3", dt.date(2026, 12, 31)),
                         [dt.date(2026, 12, 31), dt.date(2027, 1, 29), dt.date(2027, 2, 26)])
        self.assertEqual(self.days("FREQ=MONTHLY;BYDAY=TU;BYSETPOS=1,3;COUNT=4", dt.date(2026, 12, 1)),
                         [dt.date(2026, 12, 1), dt.date(2026, 12, 15), dt.date(2027, 1, 5), dt.date(2027, 1, 19)])
        self.assertEqual(self.days("FREQ=MONTHLY;BYDAY=TH;BYSETPOS=5;COUNT=2", dt.date(2026, 12, 31)),
                         [dt.date(2026, 12, 31), dt.date(2027, 4, 29)])       # months without a fifth Thursday

    def test_yearly_until_interval(self):
        self.assertEqual(self.days("FREQ=YEARLY;UNTIL=20280101T000000Z", dt.date(2026, 7, 4)),
                         [dt.date(2026, 7, 4), dt.date(2027, 7, 4)])
        self.assertEqual(self.days("FREQ=WEEKLY;INTERVAL=2;UNTIL=20261231", dt.date(2026, 12, 2)),
                         [dt.date(2026, 12, 2), dt.date(2026, 12, 16), dt.date(2026, 12, 30)])

    def test_old_daily_series_is_cheap(self):
        d = self.days("FREQ=DAILY", dt.date(1990, 1, 1), lo=dt.date(2026, 12, 1), hi=dt.date(2026, 12, 3))
        self.assertEqual(d, [dt.date(2026, 12, 1), dt.date(2026, 12, 2), dt.date(2026, 12, 3)])

    def test_unsupported_parts_refused(self):
        for rule in ("FREQ=WEEKLY;BYDAY=MO,TU;BYSETPOS=-1", "FREQ=MONTHLY;BYDAY=MO;BYSETPOS=0", "FREQ=HOURLY", "FREQ=DAILY;BYHOUR=9",
                     "FREQ=WEEKLY;BYDAY=1MO"):
            with self.assertRaises(ValueError, msg=rule):
                self.days(rule, dt.date(2026, 12, 1))

    def test_too_many_instances(self):
        with self.assertRaises(ValueError):
            self.days("FREQ=DAILY", dt.date(2026, 1, 1), lo=dt.date(2026, 1, 1), hi=dt.date(2028, 1, 1))


class TestFeedSync(unittest.TestCase):
    def test_mapping(self):
        body = feed(
            vevent("g1", "Example Hawks @ Sample Owls", "20261211T000000Z", "20261211T023000Z",
                   ["LOCATION:Sample Arena\\, Exampleton", "URL:https://team.example.org/g1",
                    "DESCRIPTION:Line one\\nLine two"]),
            vevent("g2", "Parade", "DTSTART;TZID=America/Chicago:20261212T100000", "DURATION:PT2H"),
            vevent("g3", "Holiday market", "DTSTART;VALUE=DATE:20261219", "DTEND;VALUE=DATE:20261221"),
            vevent("g4", "Concert", "20261215T190000", None, ["STATUS:CANCELLED"]),
            vevent("g5", "Board meeting", "20261216T190000"),
            vevent("g6", "Last week", "20261201T190000"))
        e = env(body)
        rc, c = e.run()
        self.assertEqual(rc, 0, e.lines)
        self.assertEqual(e.dav.summaries(), [
            ("20261210T190000", "Example Hawks @ Sample Owls"),
            ("20261212T110000", "Parade"),
            ("20261215T190000", "CANCELLED: Concert"),
            ("20261219", "Holiday market"),
            ("20261220", "Holiday market")])
        t = unfold(e.dav.get("Hawks"))
        self.assertIn("DTEND;TZID=America/New_York:20261210T213000", t)
        self.assertIn("LOCATION:Sample Arena\\, Exampleton", t)
        self.assertIn("URL;VALUE=URI:https://team.example.org/g1", t)
        self.assertIn("Line one\\nLine two", t)
        self.assertIn("X-EVENT-SYNC-KEYS:team:g1", t)
        self.assertRegex(t, r"UID:[0-9a-f]{32}@event-sync")      # keep_uids is off
        self.assertNotIn("VALARM", t)
        self.assertIn("STATUS:CANCELLED", unfold(e.dav.get("Concert")))
        self.assertIn("DTEND;TZID=America/New_York:20261212T130000", unfold(e.dav.get("Parade")))
        self.assertEqual(c["cancelled"], 1)
        rc, c = e.run()
        self.assertEqual((c["added"], c["updated"], c["unchanged"]), (0, 0, 5))

    def test_recurrence(self):
        body = feed(
            vevent("s1", "Story time", "DTSTART;TZID=America/New_York:20261027T190000",
                   "DTEND;TZID=America/New_York:20261027T200000",
                   ["RRULE:FREQ=WEEKLY;BYDAY=TU;COUNT=10", "EXDATE;TZID=America/New_York:20261215T190000"]),
            vevent("s1", "Story time (moved)", "DTSTART;TZID=America/New_York:20261223T180000",
                   "DTEND;TZID=America/New_York:20261223T190000",
                   ["RECURRENCE-ID;TZID=America/New_York:20261222T190000"]),
            vevent("s1", "Story time", "DTSTART;TZID=America/New_York:20261229T190000", None,
                   ["RECURRENCE-ID;TZID=America/New_York:20261229T190000", "STATUS:CANCELLED"]))
        e = env(body)
        rc, c = e.run()
        self.assertEqual(rc, 0, e.lines)
        # 10 Tuesdays from Oct 27: Dec 8 and later in the window, Dec 15 excluded, Dec 22 moved
        self.assertEqual(e.dav.summaries(), [
            ("20261208T190000", "Story time"),                 # after the DST change: still 19:00
            ("20261223T180000", "Story time (moved)"),
            ("20261229T190000", "CANCELLED: Story time")])
        keys = re.findall(r"X-EVENT-SYNC-KEYS:(\S+)", unfold("".join(t for _e, t in e.dav.items.values())))
        self.assertEqual(sorted(keys), ["team:s1/20261208", "team:s1/20261222", "team:s1/20261229"])

    def test_until_with_a_time_counts_to_the_minute(self):
        # both UNTILs are "the 17th" by their digits, but still the 16th in New York or before the start
        e = env(feed(vevent("u", "Utc", "20261209T190000", None, ["RRULE:FREQ=DAILY;UNTIL=20261217T045959Z"]),
                     vevent("l", "Local", "20261215T190000", None, ["RRULE:FREQ=DAILY;UNTIL=20261217T000000"])))
        rc, c = e.run()
        self.assertEqual(rc, 0, e.lines)
        days = [(s, d[:8]) for d, s in e.dav.summaries()]
        self.assertEqual((max(d for s, d in days if s == "Utc"), max(d for s, d in days if s == "Local")),
                         ("20261216", "20261216"))

    def test_unsupported_rule_is_a_parse_error(self):
        body = feed(vevent("x", "Odd", "20261210T190000", None, ["RRULE:FREQ=DAILY;BYHOUR=9"]),
                    vevent("y", "Fine", "20261211T190000"), vevent("z", "Fine 2", "20261212T190000"))
        e = env(body)
        rc, c = e.run()
        self.assertEqual((rc, c["parse_errors"], c["added"]), (0, 1, 2))

    def test_unsafe_uid_gets_a_hashed_key(self):
        e = env(feed(vevent("odd uid#1 with spaces", "Fair", "20261210T190000")), source=source(keep_uids=True))
        e.run()
        t = unfold(e.dav.get("Fair"))
        self.assertRegex(t, r"X-EVENT-SYNC-KEYS:team:h[0-9a-f]{32}\r\n")
        self.assertRegex(t, r"UID:[0-9a-f]{32}@event-sync")
        self.assertTrue(all(re.fullmatch(re.escape(COLL) + r"[0-9a-f]{32}\.ics", h) for h in e.dav.items))

    def test_gone_from_feed_is_never_deleted(self):
        e = env(feed(vevent("a", "One", "20261210T190000"), vevent("b", "Two", "20261211T190000")))
        e.run()
        e.web.pages[FEED] = feed(vevent("a", "One", "20261210T190000"))
        rc, c = e.run()
        self.assertEqual((rc, c["missing"], len(e.dav.items)), (0, 1, 2))
        self.assertTrue(all(m != "DELETE" for m, _p in e.dav.log))

    def test_broken_feed_changes_nothing(self):
        e = env(feed(vevent("a", "One", "20261210T190000")))
        e.run()
        puts = sum(1 for m, _ in e.dav.log if m == "PUT")
        e.web.pages[FEED] = "<html>maintenance</html>"
        rc, c = e.run()
        self.assertEqual((rc, c["sources_failed"]), (1, 1))
        self.assertEqual(sum(1 for m, _ in e.dav.log if m == "PUT"), puts)

    def test_size_limit(self):
        e = env(feed(vevent("a", "One", "20261210T190000", None, ["DESCRIPTION:" + "x" * 3000])),
                source=source(max_feed_bytes=1000))
        rc, c = e.run()
        self.assertEqual((rc, c["sources_failed"], len(e.dav.items)), (1, 1, 0))
        self.assertIn("too large", e.state.data["calendars"][e.cal["name"]]["sources"]["team"]["last_error"])

    def test_private_address_refused(self):
        web = Web({FEED: feed(vevent("a", "One", "20261210T190000"))})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = es.Fetcher(tmp.name, "t", transport=web, sleep=lambda s: None,
                       resolver=lambda host: ["10.0.0.5"])
        ctx = es.Ctx(f, TZ, dt.date(2026, 12, 8), dt.date(2027, 12, 8), lambda *a: True)
        with self.assertRaisesRegex(es.FetchError, "non-public"):
            es.fetch_ics_feed(source()[0], ctx)
        self.assertEqual(web.calls, [])
        self.assertTrue(os.path.isdir(f.cache_dir))


class Web503(Web):
    """Fake web whose robots.txt answers 503 (a feed host that serves nothing but the feeds)."""

    def __init__(self, pages, robots=503):
        super().__init__(pages)
        self.robots = robots

    def __call__(self, url, headers, timeout):
        if url.endswith("/robots.txt"):
            self.calls.append((url, dict(headers)))
            if isinstance(self.robots, str):
                return 200, {}, self.robots.encode()
            return self.robots, {}, b""
        return super().__call__(url, headers, timeout)


class TestRobots(unittest.TestCase):
    def test_unavailable_robots_stops_by_default(self):
        e = env(feed(vevent("a", "One", "20261210T190000")))
        e.web = Web503(e.web.pages)
        rc, c = e.run()
        self.assertEqual((rc, c["sources_failed"], len(e.dav.items)), (1, 1, 0))

    def test_unavailable_robots_allowed_by_option(self):
        e = env(feed(vevent("a", "One", "20261210T190000")), source=source(robots_unavailable_ok=True))
        e.web = Web503(e.web.pages)
        rc, c = e.run()
        self.assertEqual((rc, c["added"]), (0, 1))

    def test_existing_robots_still_obeyed(self):
        e = env(feed(vevent("a", "One", "20261210T190000")), source=source(robots_unavailable_ok=True))
        e.web = Web503(e.web.pages, robots="User-agent: *\nDisallow: /team/\n")
        rc, c = e.run()
        self.assertEqual((rc, c["sources_failed"], len(e.dav.items)), (1, 1, 0))


class TestKeepUidsAndAdoption(unittest.TestCase):
    G1 = ("0e1a2b3c4d5e6f7081920a1b", "Example Hawks @ Sample Owls", "20261211T000000Z", "20261211T020000Z")
    G2 = ("0e1a2b3c4d5e6f7081920a2c", "Example Hawks @ Test Bears", "20261213T000000Z", "20261213T020000Z")
    PAST = ("5f00aa0000000000000000aa", "Example Hawks @ Old Foes", "20261120T000000Z", "20261120T020000Z")

    def seeded(self, **over):
        e = env(feed(game(*self.G1), game(*self.G2), game(*self.PAST)),
                source=source(keep_uids=True, keep_alarms=True, robots_unavailable_ok=True), **over)
        for g in (self.G1, self.PAST):
            e.dav.items[COLL + g[0] + ".ics"] = ('"old-%s"' % g[0][:4], old_item(*g))
        e.dav.items[COLL + "manual-1.ics"] = ('"m1"', old_item("manual-1", "My own note", "20261212T150000Z",
                                                              "20261212T160000Z"))
        return e

    def test_new_entries_keep_the_feed_uid(self):
        e = env(feed(game(*self.G1)), source=source(keep_uids=True, keep_alarms=True))
        rc, c = e.run()
        self.assertEqual((rc, c["added"]), (0, 1))
        href = COLL + self.G1[0] + ".ics"
        t = unfold(e.dav.items[href][1])
        self.assertIn("UID:%s\r\n" % self.G1[0], t)
        self.assertIn("TRIGGER:-PT15M", t)
        self.assertIn("DESCRIPTION:Tickets\\nhttps://tickets.example.org/x", t)   # event's, not the alarm's
        rc, c = e.run()
        self.assertEqual((c["added"], c["updated"], c["unchanged"]), (0, 0, 1))
        e.web.pages[FEED] = feed(game(self.G1[0], self.G1[1], "20261211T003000Z", "20261211T023000Z"))
        rc, c = e.run()
        self.assertEqual((c["added"], c["updated"], list(e.dav.items)), (0, 1, [href]))
        self.assertIn("DTSTART;TZID=America/New_York:20261210T193000", unfold(e.dav.items[href][1]))

    def test_without_adopt_the_old_items_are_left_alone(self):
        e = self.seeded()
        before = dict(e.dav.items)
        rc, c = e.run()
        self.assertEqual(rc, 0, e.lines)
        self.assertEqual(c["added"], 1)                  # G2 only
        for h, v in before.items():
            self.assertEqual(e.dav.items[h], v)          # G1, the past game and the manual item untouched
        self.assertTrue(any("feed_uid_taken" in t for _lv, t in e.lines))
        self.assertEqual(len(e.dav.items), 4)

    def test_adopt_in_place(self):
        e = self.seeded(adopt_feed_uids=True)
        past_before = e.dav.items[COLL + self.PAST[0] + ".ics"]
        manual_before = e.dav.items[COLL + "manual-1.ics"]
        rc, c = e.run()
        self.assertEqual(rc, 0, e.lines)
        self.assertEqual((c["adopted"], c["updated"], c["added"]), (1, 1, 1))
        self.assertEqual(sorted(e.dav.items), sorted([COLL + g[0] + ".ics" for g in (self.G1, self.G2, self.PAST)]
                                                     + [COLL + "manual-1.ics"]))   # no duplicate, nothing gone
        t = unfold(e.dav.items[COLL + self.G1[0] + ".ics"][1])
        self.assertIn("UID:%s\r\n" % self.G1[0], t)       # same UID, same file
        self.assertIn("X-EVENT-SYNC-KEYS:team:%s" % self.G1[0], t)
        self.assertIn("DTSTART;TZID=America/New_York:20261210T190000", t)   # same instant as 00:00Z
        self.assertIn("SUMMARY:Example Hawks @ Sample Owls", t)
        self.assertIn("TRIGGER:-PT15M", t)
        self.assertIn("SEQUENCE:1", t)
        self.assertEqual(e.dav.items[COLL + self.PAST[0] + ".ics"], past_before)   # history not rewritten
        self.assertEqual(e.dav.items[COLL + "manual-1.ics"], manual_before)
        self.assertIn("adopted=1", e.levels("ok")[-1])
        rc, c = e.run()                                    # the adopted entry is ours now
        self.assertEqual((c["adopted"], c["added"], c["updated"], c["unchanged"]), (0, 0, 0, 2))
        self.assertTrue(all(m != "DELETE" for m, _p in e.dav.log))

    def test_adopt_refuses_other_file_names_and_twins(self):
        e = env(feed(game(*self.G1), game(*self.G2)), source=source(keep_uids=True), adopt_feed_uids=True)
        e.dav.items[COLL + "renamed.ics"] = ('"r"', old_item(*self.G1))
        e.dav.items[COLL + "a.ics"] = ('"a"', old_item(*self.G2))
        e.dav.items[COLL + "b.ics"] = ('"b"', old_item(*self.G2))
        before = dict(e.dav.items)
        rc, c = e.run()
        self.assertEqual((rc, c["adopted"], c["added"]), (0, 0, 0))
        self.assertEqual(e.dav.items, before)
        self.assertTrue(any("feed_uid_ambiguous" in t for _lv, t in e.lines))

    def test_dry_run_shows_the_takeover(self):
        e = self.seeded(adopt_feed_uids=True)
        before = dict(e.dav.items)
        rc, c = e.run(dry_run=True)
        self.assertEqual((rc, c["adopted"], c["updated"], c["added"]), (0, 1, 1, 1))
        self.assertEqual(e.dav.items, before)
        self.assertIn("WOULD UPDATE 2026-12-10 19:00-21:00 Example Hawks @ Sample Owls", e.out)

    def test_status_patch_leaves_the_alarm_alone(self):
        ex = es.parse_existing(COLL + "x.ics", '"x"', old_item(*self.G1))
        self.assertEqual(ex.title, "Example Hawks @ Sample Owls")
        self.assertTrue(ex.raw and not ex.managed)
        ent = es.Entry(ex.uid, ["team:" + ex.uid], "CANCELLED: x", ex.day, None, None, "", "", "", "CANCELLED", [])
        t = es.status_patch(ex, ent, "Team", ["other"])
        self.assertIn("DESCRIPTION:Reminder", t)
        self.assertIn("Status: CANCELLED", t)

    def test_managed_raw_needs_matching_key(self):
        t = old_item(*self.G1).replace("END:VEVENT", "X-EVENT-SYNC-KEYS:team:someone-else\r\nEND:VEVENT")
        self.assertFalse(es.parse_existing(COLL + "x.ics", '"x"', t).managed)
        t = old_item(*self.G1).replace("END:VEVENT", "X-EVENT-SYNC-KEYS:team:%s\r\nEND:VEVENT" % self.G1[0])
        self.assertTrue(es.parse_existing(COLL + "x.ics", '"x"', t).managed)

    def test_href_guard(self):
        with self.assertRaises(ValueError):
            es.guard_href(COLL, COLL + "abc.ics")
        self.assertEqual(es.guard_href(COLL, COLL + "abc.ics", "abc"), COLL + "abc.ics")
        with self.assertRaises(ValueError):
            es.guard_href(COLL, COLL + "../x/abc.ics", "abc")
        with self.assertRaises(ValueError):
            es.item_href(COLL, "../evil", raw=True)


class TestConfig(unittest.TestCase):
    def test_ics_feed_needs_feed_url(self):
        import os
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('[global]\ncaldav_url="http://127.0.0.1:5232"\ncaldav_user="u"\npassword_file="p"\n'
                    'state_dir="s"\nuser_agent="t"\n[[calendar]]\nname="c"\ncollection="/u/c/"\n'
                    'display_name="C"\ntimezone="America/New_York"\n[[calendar.source]]\nid="f"\ntype="ics_feed"\n')
        try:
            with self.assertRaisesRegex(ValueError, "feed_url"):
                es.load_config(f.name)
        finally:
            os.unlink(f.name)


if __name__ == "__main__":
    unittest.main()
