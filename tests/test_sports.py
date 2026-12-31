# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 philymaniz
"""Tests for the league schedule types (MLB, NHL). No network: made-up games and teams in the
shapes of the leagues' schedule services.

Run:  python3 -m unittest discover -s tests
"""
import datetime as dt
import json
import re
import unittest

from test_calendar_file import FileEnv
from test_ics_feed import FEED, feed, source, vevent
from test_meetings import fetch, load_source
from test_towncal import es


def mlb(pk, when, official, state="Scheduled", tbd=False, scores=(None, None), **kw):
    """One MLB game."""
    def side(name, score):
        """A team with its score."""
        return {"team": {"id": 1, "name": name}, **({} if score is None else {"score": score})}
    return {"gamePk": pk, "gameDate": when, "officialDate": official, "seriesDescription": "Regular Season",
            "status": {"detailedState": state, "abstractGameState": "Final" if state in ("Final", "Postponed") else "Preview",
                       "startTimeTBD": tbd}, "teams": {"away": side("River Otters", scores[0]), "home": side("Hill Goats", scores[1])},
            "venue": {"id": 1, "name": "Goat Park"}, "gameNumber": 1, "doubleHeader": "N", "ifNecessary": "N", **kw}


class TestMlb(unittest.TestCase):
    SRC = {"type": "mlb_schedule", "team": 1}

    def run_games(self, *games, **src):
        """Fetch with these games, one date entry each."""
        return fetch({**self.SRC, **src}, [("schedule?", {"dates": [{"games": [g]} for g in games]})])

    def test_games(self):
        occs, ctx, calls = self.run_games(
            mlb(1, "2026-12-11T00:10:00Z", "2026-12-10"), mlb(2, "2026-12-12T08:33:00Z", "2026-12-12", tbd=True),
            mlb(3, "2026-12-13T18:00:00Z", "2026-12-13", doubleHeader="S", gameNumber=2), {"gamePk": 4})
        self.assertEqual((ctx.items_seen, ctx.parse_errors, len(calls)), (4, 1, 1))
        self.assertIn("teamId=1&startDate=2026-12-08&endDate=2027-04-07", calls[0][0])
        a, b, c = occs
        self.assertEqual((a.title, a.day, a.start.hour, a.venue, a.category),
                         ("River Otters at Hill Goats", dt.date(2026, 12, 10), 19, "Goat Park", "Baseball, Regular Season"))
        self.assertEqual((b.start, b.day, b.notes), (None, dt.date(2026, 12, 12), ["Time not announced."]))
        self.assertEqual(c.notes, ["Doubleheader, game 2."])

    def test_postponed_game_moves_to_its_new_day(self):
        old = mlb(5, "2026-12-10T18:00:00Z", "2026-12-20", "Postponed")
        new = mlb(5, "2026-12-20T18:00:00Z", "2026-12-20")
        for games in ((old, new), (new, old)):
            occs, _ctx, _c = self.run_games(*games)
            self.assertEqual([(o.key, o.day.day, o.status) for o in occs], [("src:5", 20, "CONFIRMED")])
        occs, _ctx, _c = self.run_games(old)
        self.assertEqual([(o.day.day, o.status) for o in occs], [(10, "POSTPONED")])

    def test_scores_only_when_asked(self):
        game = mlb(6, "2026-12-08T18:00:00Z", "2026-12-08", "Final", scores=(4, 0))
        self.assertEqual(self.run_games(game)[0][0].title, "River Otters at Hill Goats")
        self.assertEqual(self.run_games(game, show_scores=True)[0][0].title, "River Otters at Hill Goats (4-0)")

    def test_no_dates(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("schedule?", {"message": "x"})])


def nhl(ident, when, day, schedule="OK", state="FUT", scores=(None, None), **kw):
    """One NHL game."""
    def side(place, name, score):
        """A team with its score."""
        return {"placeName": {"default": place}, "commonName": {"default": name}, **({} if score is None else {"score": score})}
    return {"id": ident, "gameType": 2, "gameDate": day, "startTimeUTC": when, "venue": {"default": "Ice Hall"},
            "gameState": state, "gameScheduleState": schedule, "tvBroadcasts": [{"network": "TV1"}, {"network": "TV2"}],
            "awayTeam": side("Lake City", "Pikes", scores[0]), "homeTeam": side("Hilltown", "Owls", scores[1]),
            "gameCenterLink": "/gamecenter/lak-vs-hil/%s" % ident, **kw}


class TestNhl(unittest.TestCase):
    SRC = {"type": "nhl_schedule", "team": "hil"}

    def test_games(self):
        occs, ctx, calls = fetch(dict(self.SRC, show_scores=True), [("club-schedule-season/HIL/now", {"games": [
            nhl(1, "2026-10-10T23:00:00Z", "2026-10-10", state="OFF"),
            nhl(2, "2026-12-08T18:00:00Z", "2026-12-08", state="FINAL", scores=(0, 3)),
            nhl(3, "2026-12-11T00:00:00Z", "2026-12-10"), nhl(4, "2026-12-12T05:00:00Z", "2026-12-12", "TBD"),
            nhl(5, "2026-12-14T00:00:00Z", "2026-12-13", "PPD"), nhl(6, "2026-12-15T00:00:00Z", "2026-12-14", "CNCL"),
            {"id": 7}]})])
        self.assertEqual((len(calls), ctx.items_seen, ctx.parse_errors), (1, 7, 1))
        self.assertEqual([(o.title, o.day.day, o.status) for o in occs],
                         [("Lake City Pikes at Hilltown Owls (0-3)", 8, "CONFIRMED"),
                          ("Lake City Pikes at Hilltown Owls", 10, "CONFIRMED"),
                          ("Lake City Pikes at Hilltown Owls", 12, "CONFIRMED"),
                          ("Lake City Pikes at Hilltown Owls", 13, "POSTPONED"),
                          ("Lake City Pikes at Hilltown Owls", 14, "CANCELLED")])
        self.assertEqual((occs[1].start.hour, occs[1].notes, occs[1].venue, occs[1].source_url),
                         (19, ["TV: TV1, TV2"], "Ice Hall", "https://www.nhl.com/gamecenter/lak-vs-hil/3"))
        self.assertEqual((occs[2].start, occs[2].notes[0]), (None, "Time not announced."))

    def test_no_games(self):
        with self.assertRaises(es.SourceError):
            fetch(self.SRC, [("club-schedule", [])])


class TestLength(unittest.TestCase):
    """Start and end of a game in the written calendar file: a league gives no end time."""
    NHL = {"id": "owls", "type": "nhl_schedule", "team": "HIL", "priority": 20}
    MLB = {"id": "goats", "type": "mlb_schedule", "team": 1}

    def exported(self, *sources, **over):
        """{source id: (start, end)} in local time, and the env after one run; every source has one event at 7 pm."""
        e = FileEnv({"https://api-web.nhle.com/v1/club-schedule-season/HIL/now": json.dumps(
                         {"games": [nhl(1, "2026-12-11T00:00:00Z", "2026-12-10")]}),
                     "https://statsapi.mlb.com/api/v1/schedule?sportId=1&teamId=1&startDate=2026-12-08&endDate=2028-01-12":
                         json.dumps({"dates": [{"games": [mlb(1, "2026-12-13T00:00:00Z", "2026-12-12")]}]}),
                     FEED: feed(vevent("a", "Practice", "20261215T000000Z"),
                                vevent("b", "Beer league hockey", "20261216T000000Z", "20261216T011500Z"))},
                    filters={}, source=[dict(s) for s in sources], **over)
        rc, _counts = e.run()
        self.assertEqual(rc, 0, e.lines)
        out = {}
        for text in e.events().values():
            at = [re.search(r"%s;TZID=America/New_York:\d{8}T(\d{4})00" % k, text)[1] for k in ("DTSTART", "DTEND")]
            out.setdefault(re.search(r"X-EVENT-SYNC-KEYS:(\w+)", text)[1], []).append(tuple(at))
        return {k: sorted(v) for k, v in out.items()}, e

    def test_nhl_two_and_a_half_hours_and_the_others_one(self):
        got, e = self.exported(self.NHL, self.MLB, *source())
        self.assertEqual(got, {"owls": [("1900", "2130")], "goats": [("1900", "2000")],
                               "team": [("1900", "2000"), ("1900", "2015")]})
        text = next(t for t in e.events().values() if "owls" in t)
        self.assertIn("7:00 PM - 9:30 PM (end time not announced)", text.replace("\\", ""))
        _rc, counts = e.run()
        self.assertEqual((counts["added"], counts["updated"], counts["unchanged"]), (0, 0, 4))

    def test_a_length_in_the_config_wins_and_an_end_of_the_feed_stays(self):
        for minutes, end in ((60, "2000"), (180, "2200")):
            got, _e = self.exported(self.NHL, self.MLB, *source(), default_duration_minutes=minutes)
            self.assertEqual(got, {"owls": [("1900", end)], "goats": [("1900", end)],
                                   "team": sorted([("1900", end), ("1900", "2015")])})


class TestConfig(unittest.TestCase):
    def test_team(self):
        for src in ({"type": "mlb_schedule"}, {"type": "mlb_schedule", "team": "111"}, {"type": "mlb_schedule", "team": True},
                    {"type": "nhl_schedule", "team": "../x"}, {"type": "nhl_schedule", "team": 6}):
            with self.assertRaises(ValueError, msg=src):
                load_source(src)
        load_source({"type": "mlb_schedule", "team": 111})
        load_source({"type": "nhl_schedule", "team": "BOS"})


if __name__ == "__main__":
    unittest.main()
