"""One team's games out of the shared calendar of a league (docs/sources.md, "One team out of a shared calendar").
The league, its teams, and its rink are made up.

Run:  python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import os
import re
import tempfile
import unittest
from unittest import mock

from test_ics_feed import unfold, vevent
from test_meetings import load_source
from test_towncal import BASE, Env, Web, es

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

NORTH = "https://calendar.example.org/north.ics"
SOUTH = "https://calendar.example.org/south.ics"
TEAM = [r"(?i)\briver\s+otters\b"]
OTHERS = [vevent("o1@example.org", "Mud Newts Vs Comets", "20270222T000000Z", "20270222T012000Z"),
          vevent("o2@example.org", "Otters of Exampleton Vs Comets", "20270222T013000Z", "20270222T025000Z"),
          vevent("o3@example.org", "Rink closed", "DTSTART;VALUE=DATE:20270301")]


def shared(*events):
    """A league feed as a calendar program writes it: times in UTC, the zone only named, no places."""
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Example//Shared calendar//EN", "X-WR-CALNAME:League",
                        "X-WR-TIMEZONE:America/New_York"] + OTHERS + list(events) + ["END:VCALENDAR"]) + "\r\n"


def game(uid, title, start="20270222T000000Z", end="20270222T012000Z", extra=()):
    return vevent(uid + "@example.org", title, start, end, extra)


def source(sid, url, **over):
    return dict({"id": sid, "name": sid.title() + " Division", "type": "ics_feed", "feed_url": url, "only_title": TEAM}, **over)


def env(north, south=None, source_keys=None, **cal):
    pages, sources = {NORTH: north}, [source("north", NORTH, **(source_keys or {}))]
    if south is not None:
        pages[SOUTH] = south
        sources.append(source("south", SOUTH, **(source_keys or {})))
    e = Env(pages, source=sources, filters={}, **cal)
    e.today = dt.date(2027, 1, 1)
    return e


def entries(e):
    """[(title, start, end, place)] of the calendar; the times as they are written, with their zone."""
    out = []
    for _tag, text in e.dav.items.values():
        v = unfold(text).split("BEGIN:VEVENT")[1]
        out.append(tuple((re.search(r"\n%s[;:]([^\r]*)" % k, v) or ["", ""])[1] for k in ("SUMMARY", "DTSTART", "DTEND", "LOCATION")))
    return sorted(out)


def titles(e):
    return [x[0] for x in entries(e)]


class TestOneTeam(unittest.TestCase):
    def test_only_the_teams_games_however_they_are_written(self):
        names = ["River Otters Vs Mud Newts", "Comets Vs river otters", "RIVER OTTERS vs COMETS", "Comets V River  Otters",
                 "Playoffs 1 River Otters Vs 4 Mud Newts", "River Otters Vs Comets Championship Game"]
        e = env(shared(*(game("g%d" % n, t, "202702%02dT000000Z" % (22 + n), "202702%02dT012000Z" % (22 + n))
                         for n, t in enumerate(names))))
        self.assertEqual(e.run()[0], 0)
        self.assertEqual(titles(e), sorted(["River Otters Vs Mud Newts", "Comets Vs river otters", "RIVER OTTERS vs COMETS",
                                            "Comets V River Otters", "Playoffs 1 River Otters Vs 4 Mud Newts",
                                            "River Otters Vs Comets Championship Game"]))

    def test_the_time_is_local_and_the_end_is_the_feeds(self):
        e = env(shared(game("g", "River Otters Vs Comets"), game("s", "River Otters Vs Mud Newts", "20270710T230000Z", "20270711T002000Z")))
        e.run()
        ny = "TZID=America/New_York:"
        self.assertEqual([x[1:3] for x in entries(e)], [(ny + "20270221T190000", ny + "20270221T202000"),
                                                        (ny + "20270710T190000", ny + "20270710T202000")])

    def test_no_game_yet_is_no_fault(self):
        for mirror in (False, True):
            e = env(shared(), mirror_delete=mirror)
            self.assertEqual(e.run()[0], 0)
            self.assertEqual((entries(e), e.levels("warn")), ([], []))

    def test_repeating_event_each_date_by_its_own_title(self):
        """A league enters a week of games as one repeating event and then renames the single dates."""
        rule = ["RRULE:FREQ=WEEKLY;UNTIL=20270222T045959Z;BYDAY=SU"]
        ny = ";TZID=America/New_York:"

        def one(day, title, at="190000"):
            return game("week", title, "DTSTART" + ny + day + "T" + at, None, ["RECURRENCE-ID" + ny + day + "T190000"])
        for base, want in (("River Otters Vs Comets", ["River Otters Vs Comets", "River Otters Vs Mud Newts"]),
                           ("League game", ["River Otters Vs Mud Newts"])):
            e = env(shared(game("week", base, "DTSTART" + ny + "20270131T190000", "DTEND" + ny + "20270131T202000", rule),
                           one("20270207", "River Otters Vs Mud Newts", "204500"), one("20270214", "Mud Newts Vs Comets"),
                           one("20270221", "Comets Vs Mud Newts")))
            self.assertEqual(e.run()[1]["parse_errors"], 0)
            self.assertEqual(titles(e), want)
            self.assertIn("TZID=America/New_York:20270207T204500", [x[1] for x in entries(e)])


class TestChanges(unittest.TestCase):
    def changed(self, *after, mirror=False):
        e = env(shared(game("g", "River Otters Vs Comets")), mirror_delete=mirror)
        e.run()
        e.web.pages[NORTH] = shared(*after)
        self.assertEqual(e.run()[0], 0)
        return e

    def test_a_moved_game_moves(self):
        for start, want in (("20270222T010000Z", "20270221T200000"), ("20270302T003000Z", "20270301T193000")):
            e = self.changed(game("g", "River Otters Vs Comets", start, None))
            self.assertEqual([x[1] for x in entries(e)], ["TZID=America/New_York:" + want])

    def test_a_game_entered_anew_on_the_same_evening_is_the_same_entry(self):
        for start, want in (("20270222T010000Z", ["T200000"]), ("20270302T000000Z", ["T190000", "T190000"])):
            e = self.changed(game("new", "River Otters Vs Comets", start, None))
            self.assertEqual([x[1][-7:] for x in entries(e)], want)

    def anew(self, mirror, old=(), change=None, new="Third Hall", **keys):
        """A game is deleted and entered anew on the same evening with another place. old: what its first event says;
        change: new values of the keys at the same time. ((added, updated, deleted), same UID, places)"""
        e = env(shared(game("g", "River Otters Vs Comets", extra=old)), source_keys=keys, mirror_delete=mirror)
        e.run()
        e.run()
        before = set(e.dav.items)
        e.cal["source"][0].update(change or {})
        e.web.pages[NORTH] = shared(game("new", "River Otters Vs Comets", "20270222T010000Z", None, ["LOCATION:" + new]))
        rc, n = e.run()
        self.assertEqual(rc, 0)
        return (n["added"], n["updated"], n.get("deleted", 0)), before == set(e.dav.items), [x[3] for x in entries(e)]

    def test_entered_anew_with_a_place_where_the_config_gave_one(self):
        for mirror in (False, True):
            for keys in (TestPlace.PLACE, {"venue": "Rink; Hall \\ 2, Exampleton"}, {"address": "1 Rink Road"}):
                self.assertEqual(self.anew(mirror, **keys), ((0, 1, 0), True, ["Third Hall"]))

    def test_entered_anew_with_another_place_than_the_feed_named(self):
        """Another place is another game, as without the keys: only a place of the config is no proof."""
        for keys in ({}, TestPlace.PLACE):
            self.assertEqual(self.anew(False, ["LOCATION:Other Arena"], **keys), ((1, 0, 0), False, ["Other Arena", "Third Hall"]))
            self.assertEqual(self.anew(True, ["LOCATION:Other Arena"], **keys), ((1, 0, 1), False, ["Third Hall"]))

    def test_entered_anew_in_the_run_in_which_the_config_changes(self):
        """The entry still has the older place of the config then, which looks like one that a feed named."""
        for mirror, want in ((False, ((1, 0, 0), False, ["Old Rink", "Third Hall"])), (True, ((1, 0, 1), False, ["Third Hall"]))):
            self.assertEqual(self.anew(mirror, change={"venue": "New Rink"}, venue="Old Rink"), want)

    def test_a_game_that_is_gone_stays_unless_mirrored(self):
        self.assertEqual(titles(self.changed()), ["River Otters Vs Comets"])
        self.assertEqual(titles(self.changed(mirror=True)), [])

    def test_a_cancelled_game_says_so(self):
        for title, extra, want in (("Cancelled River Otters Vs Comets", (), "Cancelled River Otters Vs Comets"),
                                   ("River Otters Vs Comets canceled", (), "River Otters Vs Comets canceled"),
                                   ("River Otters Vs Comets", ["STATUS:CANCELLED"], "CANCELLED: River Otters Vs Comets")):
            e = self.changed(game("g", title, extra=extra))
            self.assertEqual(titles(e), [want])
            self.assertIn("STATUS:CANCELLED", next(iter(e.dav.items.values()))[1])

    def test_a_postponed_game_is_tentative(self):
        e = self.changed(game("g", "River Otters Vs Comets - postponed"))
        self.assertEqual(titles(e), ["River Otters Vs Comets - postponed"])
        self.assertIn("STATUS:TENTATIVE", next(iter(e.dav.items.values()))[1])


class TestTwoFeeds(unittest.TestCase):
    def test_both_in_one_calendar_and_the_same_game_once(self):
        e = env(shared(game("a", "River Otters Vs Comets"), game("b", "River Otters Vs Mud Newts", "20270301T000000Z")),
                shared(game("c", "River Otters Vs Comets"), game("d", "River Otters Vs Larks", "20270303T000000Z")))
        e.run()
        self.assertEqual(titles(e), ["River Otters Vs Comets", "River Otters Vs Larks", "River Otters Vs Mud Newts"])

    def test_two_games_on_one_evening(self):
        """Two teams of one name in two divisions: titles with the same team look alike, so its words are left out."""
        feeds = (shared(game("a", "River Otters Vs Comets")), shared(game("c", "River Otters Vs Larks", "20270222T013000Z")))
        e = env(*feeds)
        e.run()
        self.assertEqual(len(titles(e)), 1)                  # without the setting one game hides the other
        e = env(*feeds, match_ignore_words=["river", "otters", "vs"])
        e.run()
        self.assertEqual(titles(e), ["River Otters Vs Comets", "River Otters Vs Larks"])
        e = env(feeds[0], feeds[0], match_ignore_words=["river", "otters", "vs"])
        e.run()
        self.assertEqual(titles(e), ["River Otters Vs Comets"])

    def test_two_games_against_one_opponent_on_one_evening(self):
        """The limit of the rule "same day, within three hours, same opponent", as the section says it."""
        one, two = game("a", "River Otters Vs Comets"), game("b", "River Otters Vs Comets", "20270222T020000Z", None)
        ignore = ["river", "otters", "vs"]
        for feeds, want in (((shared(one, two),), 2), ((shared(one), shared(two)), 1)):
            e = env(*feeds, match_ignore_words=ignore)
            e.run()
            self.assertEqual(len(titles(e)), want)


class TestTheExampleOfTheDocs(unittest.TestCase):
    def config(self):
        """The path of a config file with exactly what the section shows, in a folder of its own."""
        with open(os.path.join(ROOT, "docs", "sources.md"), encoding="utf-8") as f:
            section = f.read().split("## One team out of a shared calendar\n")[1].split("\n## ")[0]
        path = os.path.join(tempfile.mkdtemp(dir=BASE.name), "c.toml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(re.search(r"```toml\n(.*?)```", section, re.S)[1])
        return path

    def test_it_does_what_the_section_says(self):
        path = self.config()
        cal = es.load_config(path)["calendar"][0]
        pages = {NORTH: shared(game("a", "River Otters Vs Comets")),
                 SOUTH: shared(game("c", "3 river otters Vs 2 Larks Playoffs", "20270222T013000Z", None))}
        e = Env(pages, **{k: v for k, v in cal.items() if k not in ("file", "name")})
        e.today = dt.date(2027, 1, 1)
        self.assertEqual(e.run()[0], 0)
        ny, place = "TZID=America/New_York:20270221T", "Example Ice Rink\\, 1 Rink Road\\, Exampleton"
        self.assertEqual(entries(e), [("3 river otters Vs 2 Larks Playoffs", ny + "203000", ny + "220000", place),
                                      ("River Otters Vs Comets", ny + "190000", ny + "202000", place)])

    def test_the_file_it_names(self):
        """The config as it is shown, with its file in the home folder: a run, the same again, and a moved game."""
        path = self.config()
        home = os.path.dirname(path)
        day = (dt.date.today() + dt.timedelta(days=9)).strftime("%Y%m%d")
        web = Web({NORTH: shared(game("a", "River Otters Vs Comets", day + "T170000Z", day + "T182000Z")),
                   SOUTH: shared(game("c", "River Otters Vs Larks", day + "T183000Z", None))})

        def run():
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, {"HOME": home}), \
                    mock.patch.object(es, "default_resolver", lambda host: ["192.0.2.1"]), \
                    mock.patch.object(es.Fetcher, "_wait", lambda *_a: None):
                rc = es.main(["--config", path, "run", "--force"], transport=web, environ={})
            self.assertEqual(rc, 0, err.getvalue())
            with open(os.path.join(home, "river-otters.ics"), "rb") as f:
                text = f.read()
            found = {}
            for v in unfold(text.decode()).split("BEGIN:VEVENT")[1:]:
                p = [re.search(r"\n%s[;:]([^\r]*)" % k, v)[1] for k in ("SUMMARY", "UID", "DTSTART", "LOCATION")]
                found[p[0]] = p[1:]
            return out.getvalue(), text, found
        out, text, first = run()
        self.assertIn(": 2 events added, 0 changed, 0 as before.", out)
        self.assertEqual(sorted(first), ["River Otters Vs Comets", "River Otters Vs Larks"])
        self.assertEqual({v[2] for v in first.values()}, {"Example Ice Rink\\, 1 Rink Road\\, Exampleton"})
        out, again, _found = run()
        self.assertIn(": 0 events added, 0 changed, 2 as before.", out)
        self.assertEqual(again, text)
        web.pages[NORTH] = shared(game("a", "River Otters Vs Comets", day + "T150000Z", None))
        out, _text, moved = run()
        self.assertIn(": 0 events added, 1 changed, 1 as before.", out)
        self.assertNotEqual(moved["River Otters Vs Comets"][1], first["River Otters Vs Comets"][1])
        self.assertEqual({k: v[0] for k, v in moved.items()}, {k: v[0] for k, v in first.items()})


class TestPlace(unittest.TestCase):
    PLACE = {"venue": "Example Ice Rink", "address": "1 Rink Road, Exampleton"}

    def places(self, **over):
        e = env(shared(game("a", "River Otters Vs Comets"),
                       game("b", "River Otters Vs Larks", "20270301T000000Z", None, ["LOCATION:Other Arena"])), source_keys=over)
        e.run()
        return [x[3] for x in entries(e)]

    def test_the_place_of_the_config_only_where_the_feed_has_none(self):
        self.assertEqual(self.places(), ["", "Other Arena"])
        self.assertEqual(self.places(**self.PLACE), ["Example Ice Rink\\, 1 Rink Road\\, Exampleton", "Other Arena"])
        self.assertEqual(self.places(venue="Example Ice Rink"), ["Example Ice Rink", "Other Arena"])
        self.assertEqual(self.places(only_venue=["Ice Rink"], **self.PLACE), ["Example Ice Rink\\, 1 Rink Road\\, Exampleton"])

    def test_an_address_alone_is_the_place(self):
        address = self.PLACE["address"]
        self.assertEqual(self.places(address=address), ["1 Rink Road\\, Exampleton", "Other Arena"])
        self.assertEqual(self.places(address=address, only_venue=["Rink Road"]), ["1 Rink Road\\, Exampleton"])
        self.assertEqual(self.places(address=address, only_venue=["Ice Rink"]), [])

    def test_a_place_that_is_no_text_is_refused(self):
        for key in ("venue", "address"):
            with self.assertRaisesRegex(ValueError, "%s must be a text" % key):
                load_source(source("north", NORTH, **{key: ["Example Ice Rink"]}))

    def shared_game(self, north, south, named=None, later=False):
        """Places of a game that is in both feeds. named: what the second feed says; later: the keys come after a first run."""
        e = env(shared(game("a", "River Otters Vs Comets")),
                shared(game("c", "River Otters Vs Comets", extra=["LOCATION:" + named] if named else [])),
                match_ignore_words=["river", "otters", "vs"])
        if later:
            e.run()
        for src, keys in zip(e.cal["source"], (north, south)):
            src.update(keys)
        e.run()
        return [x[3] for x in entries(e)]

    def test_a_named_place_is_not_replaced_in_a_merge(self):
        self.assertEqual(self.shared_game(self.PLACE, {}, "Other Arena", later=True), ["Other Arena"])

    def test_a_named_place_is_not_mixed_with_the_one_of_the_config(self):
        for north, south in (({"address": self.PLACE["address"]}, {}), (self.PLACE, {"priority": 10})):
            self.assertEqual(self.shared_game(north, south, "Other Arena", later=True), ["Other Arena"])

    def test_a_named_place_does_not_make_two_entries_of_a_game(self):
        for south in ({}, {"priority": 10}):
            self.assertEqual(self.shared_game(self.PLACE, south, "Other Arena"), ["Other Arena"])

    def test_two_places_of_the_config(self):
        """No feed names one: a new game is two entries. One that is an entry already stays one, and the source that goes
        first gives the place, with nothing of the other."""
        both = "Example Ice Rink\\, 1 Rink Road\\, Exampleton"
        for north, south, first, second in ((self.PLACE, {"venue": "Second Hall"}, both, "Second Hall"),
                                            (self.PLACE, {"venue": "Second Hall", "priority": 10}, "Second Hall", both),
                                            ({"address": "1 Rink Road"}, {"venue": "Second Hall"}, "1 Rink Road", "Second Hall")):
            self.assertEqual(sorted(self.shared_game(north, south)), sorted([first, second]))
            self.assertEqual(self.shared_game(north, south, later=True), [first])

    def test_the_same_title_at_two_venues(self):
        e = env(shared(game("a", "Story Time")), shared(game("c", "Story Time")), source_keys={"only_title": ["Story Time"]})
        e.cal["source"][0].update(venue="Elm Hall")
        e.cal["source"][1].update(venue="Oak Room")
        for _ in range(3):
            e.run()
            self.assertEqual(sorted(x[3] for x in entries(e)), ["Elm Hall", "Oak Room"])
        e.web.pages[NORTH] = 500                             # also while one of them cannot be read
        e.run()
        self.assertEqual(sorted(x[3] for x in entries(e)), ["Elm Hall", "Oak Room"])

    def test_the_other_feed_names_the_place_while_the_source_is_down(self):
        for mirror in (False, True):
            e = env(shared(game("a", "River Otters Vs Comets")), shared(), mirror_delete=mirror,
                    match_ignore_words=["river", "otters", "vs"])
            e.cal["source"][0].update(self.PLACE)
            e.run()
            e.run()
            uids, north = set(e.dav.items), e.web.pages[NORTH]
            e.web.pages[NORTH] = 500
            e.web.pages[SOUTH] = shared(game("c", "River Otters Vs Comets", extra=["LOCATION:Other Arena"]))
            self.assertEqual((e.run()[1]["sources_failed"], set(e.dav.items)), (1, uids))
            e.web.pages[NORTH] = north
            e.run()
            for _ in range(2):
                self.assertEqual((set(e.dav.items), [x[3] for x in entries(e)]), (uids, ["Other Arena"]))
                e.run()

    def test_three_sources_of_which_one_names_the_place(self):
        """Two different places of the config keep the game apart, and the named one joins one of them: give every
        source that can list the same game the same place, and it is one entry."""
        both = "Example Ice Rink\\, 1 Rink Road\\, Exampleton"
        for second, want in (({"venue": "Second Hall"}, [both, "Other Arena"]), (self.PLACE, ["Other Arena"])):
            e = env(shared(game("a", "River Otters Vs Comets")), shared(game("b", "River Otters Vs Comets")),
                    match_ignore_words=["river", "otters", "vs"])
            third = "https://calendar.example.org/third.ics"
            e.cal["source"].append(source("third", third))
            e.web.pages[third] = shared(game("c", "River Otters Vs Comets", extra=["LOCATION:Other Arena"]))
            e.cal["source"][0].update(self.PLACE)
            e.cal["source"][1].update(second)
            e.run()
            self.assertEqual(sorted(x[3] for x in entries(e)), want)

    def test_only_venue_judges_each_source_before_the_merge(self):
        feeds = shared(game("a", "River Otters Vs Comets")), shared(game("c", "River Otters Vs Comets", extra=["LOCATION:Other Arena"]))
        e = env(*feeds, source_keys={"only_venue": ["Ice Rink"]})
        e.cal["source"][0].update(self.PLACE)
        e.run()
        self.assertEqual([x[3] for x in entries(e)], ["Example Ice Rink\\, 1 Rink Road\\, Exampleton"])

    def test_blanks_are_no_place(self):
        self.assertEqual(self.places(venue="  ", address=" \n"), ["", "Other Arena"])
        self.assertEqual(self.places(venue="  ", address=" 1 Rink Road "), ["1 Rink Road", "Other Arena"])
        self.assertEqual(self.places(venue=" ", only_venue=["^$"]), [""])


class TestUpgrade(unittest.TestCase):
    """0.9.0 ignored venue and address of an ics_feed source, so a run without them stands for it here."""

    def upgraded(self, only_venue, mirror, **keys):
        """(entries before, counts of the dry run, counts of the run, entries after)"""
        e = env(shared(game("a", "River Otters Vs Comets"),
                       game("b", "River Otters Vs Larks", "20270301T000000Z", None, ["LOCATION:Example Ice Rink"]),
                       game("c", "River Otters Vs Moles", "20270308T000000Z", None, ["LOCATION:Other Arena"])),
                source_keys={"only_venue": only_venue} if only_venue else {}, mirror_delete=mirror)
        e.run()
        e.run()
        before = {uid: text for uid, (_tag, text) in e.dav.items.items()}
        e.cal["source"][0].update(keys)
        counts = []
        for dry in (True, False, False):
            rc, n = e.run(dry_run=dry)
            self.assertEqual(rc, 0)
            counts.append((n["added"], n["updated"], n.get("deleted", 0)))
        self.assertEqual(counts[0], counts[1])           # the dry run said it
        self.assertEqual(counts[2], (0, 0, 0))
        return before, counts[1], {uid: text for uid, (_tag, text) in e.dav.items.items()}

    def test_the_place_is_written_once(self):
        for mirror in (False, True):
            before, counts, after = self.upgraded(None, mirror, **TestPlace.PLACE)
            self.assertEqual(counts, (0, 1, 0))
            self.assertEqual(before.keys(), after.keys())

    def test_only_venue_lets_in_what_it_kept_out(self):
        for mirror in (False, True):
            before, counts, after = self.upgraded(["Ice Rink"], mirror, **TestPlace.PLACE)
            self.assertEqual((len(before), counts, len(after)), (1, (1, 0, 0), 2))
            self.assertLessEqual(before.items(), after.items())
            _before, counts, _after = self.upgraded(["Ice Rink"], mirror, address="1 Rink Road, Exampleton")
            self.assertEqual(counts, (0, 0, 0))          # only_venue looks at the address alone then

    def test_a_pattern_for_no_place_does_not_match_any_more(self):
        """Such an entry stays as every event that moves out of a filter, and a mirror calendar deletes it."""
        for mirror, want in ((False, (0, 1, 0)), (True, (0, 0, 1))):
            _before, counts, _after = self.upgraded(["^$", "Other Arena"], mirror, **TestPlace.PLACE)
            self.assertEqual(counts, want)
            _before, counts, _after = self.upgraded(["^$", "Ice Rink"], mirror, **TestPlace.PLACE)
            self.assertEqual(counts, (0, 1, 0))          # another pattern matches the new place


if __name__ == "__main__":
    unittest.main()
